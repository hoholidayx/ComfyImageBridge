# 任务状态查询

图片、语音与视频可分别用 `image_status`、`tts_status`、`video_status` 查询 `status_detail`。视频也可用 `GET /api/v1/jobs/{id}`，两者都使用提交回执的 `task_id` 和同一 Bearer 身份。MCP 状态工具通过 `outputSchema` 公布字段，`structuredContent` 和 JSON 文本块承载同一份回执。宿主按顶层 `state` 处理结果，从详情中选取用户当前关心的信息。

下例为合成数据。采样已经走到第 12 步，近期步速足以估算采样剩余时间。整张图片还要解码、取回并校验，当前没有足够的整单样本。

```json
{
  "task_id": "00000000-0000-4000-8000-000000000001",
  "state": "running",
  "status_detail": {
    "phase": "sampling",
    "reason_code": null,
    "observed_at": "2026-12-03T08:00:30+00:00",
    "freshness": "fresh",
    "timing": {"elapsed_seconds": 30, "queued_seconds": 8, "running_seconds": 22},
    "queue": null,
    "progress": {"scope": "phase", "unit": "step", "current": 12, "total": 40, "observed_at": "2026-12-03T08:00:30+00:00"},
    "eta": {"phase": {"min_seconds": 25, "max_seconds": 35, "source": "step_rate", "sample_count": 8}, "task": null},
    "context": {"kind": "image", "model": "qwen-image-2.1", "preset": "quality", "width": 1024, "height": 1024, "reference_count": 0},
    "next_action": "poll",
    "poll_after_seconds": 2
  }
}
```

## 如何读取

| 字段 | 含义 |
| --- | --- |
| `phase` | 常见阶段依次有 `queued`、`preparing`、`loading_model`、`encoding_inputs`、`sampling`、`decoding`、`saving`、`collecting`、`verifying` 和 `ready`。视频可能有 `encoding_video`，CPU 配音有 `synthesizing`。只能确认在运行时为 `running`。等待环境为 `waiting_backend`，正在查证提交或执行为 `reconciling`。按实际观测显示，缓存和节点能力会影响能看到的阶段。 |
| `reason_code` | 当前可确认的原因，例如 `thermal_cooldown`、`external_gpu_busy` 或 `backend_unavailable`。结合原 `state`、`error_code` 和 `environment_error` 区分暂时等待与任务失败。 |
| `observed_at`、`freshness` | 最近一次确认状态的 UTC 时间。活动观测在 15 秒内为 `fresh`，超出为 `stale`，缺少时间为 `unknown`，终态为 `final`。反复查询不会刷新观测。进度计数另有自己的 `observed_at`。 |
| `timing` | 单位为秒。总耗时从受理算到当前或终态。排队耗时从受理算到首次确认执行，包含执行前的准备。执行耗时从确认执行算到当前或产物校验结束。失联时执行计时停在最近确认处。无法确认的耗时为 `null`。 |
| `queue` | `ahead` 是同一范围内前方的任务数。CPU 队列 `cpu` 包含正在合成的任务。共享派发队列 `bridge_gpu` 包含前方图片、视频和仍占用派发环节的任务。进入 `comfyui` 后按后端实际优先级计算。云端适配器可用 `provider` 转交供应商报告的位置。只有数量对外可见。已确认队首为 `0`，位置未知为 `null`。 |
| `progress` | 带作用范围、单位和观测时间的实测计数。采样 `12/40 step` 对应当前节点。其他节点报告通用计数时单位为 `unit`。进入新节点或失去有效观测后撤下旧计数。CPU 合成的计数为 `null`。 |
| `eta.phase`、`eta.task` | 当前阶段和距 Bridge 产物可取的剩余秒数区间。来源与样本量用于判断是否适合转述。任何一项均可独立为 `null`。 |
| `context` | 按媒体类型提供已知属性。图片有模型、档位、参考图数和已知画布或请求比例；语音有 profile 和通道；视频有工作流、尺寸、目标帧数和帧率。视频的 `frames / fps` 是成片时长。 |
| `next_action`、`poll_after_seconds` | `poll` 时给出建议再查间隔，通常运行中 2 秒、排队 5 秒、查证或观测陈旧时 10 秒。`fetch_result` 表示产物可取，`stop` 表示跟踪结束，`inspect` 表示自动查证窗口已结束，应保留原 ID 供诊断。后三种的间隔为 `null`。 |

## 剩余时间的依据

- `step_rate` 使用同一采样节点最近至多 8 个有效步间隔，至少取得 3 个才返回范围。节点切换、计数重置与重新连接均重新取样。
- `history` 使用同一部署内已通过产物校验的任务。图片按模型、档位、画布参数和参考图规模分组，视频加入工作流版本、目标尺寸、帧数和输入种类，CPU 配音按模型、线程和每 32 字符一档的长度分组。每库保留最近 2048 个样本，从同组最近 32 个取值。运行中只取耗时超过当前已用时间的样本，至少 8 个才返回经验区间，取剩余耗时的约 20% 至 80% 分位。
- `queue_history` 合计前方任务和本任务的剩余区间。等待 Bridge 派发的任务还需可比的素材准备耗时。跨队列按已登记的 prompt 归并，返回参与分组中最小的样本量。前方有未知外部任务、降温或历史不足时省略整单估时。
- 云端扩展可映射供应商的 `provider` 估时；供应商报告的渲染剩余时间只适用于渲染阶段。首版提供离线契约替身。下次查询间隔由跟踪策略决定，与承诺完成时间无关。

同一任务重连继续查询原 ID。采样走完后，宿主等待 `completed` 再调用对应取件接口；附件是否送达由宿主的交付回执确认。

0.17.0 正式机已从两种 MCP 传输查到相同任务，并在真实图片与视频上取得按步速计算的阶段区间。CPU 配音用第九条同档任务验证了历史估时，实测耗时曾超出返回区间。宿主转述时可使用“按最近同类任务估计”。[正式机观测与偏差](mcp-rollout.md)
