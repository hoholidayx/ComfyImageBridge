# ComfyBridge 原生任务接口

原生服务和 `/mcp` 共用 Ubuntu 上的 Bridge 监听端口。H3 Omni 有两个独立工作流，共用任务队列与执行守护。

| 工作流 | 输入 |
| --- | --- |
| `h3-omni-hybrid-v1` | 两张首尾帧图。首帧兼作 `<Picture 1>`。 |
| `h3-omni-multiref-hybrid-v1` | 两张首尾帧图与 1–9 张有序参考图。`<Picture N>` 引用第 N 张参考图。 |

两者默认输出 768×448、124 帧、24 fps 的 MP4。两个入口均可通过 `input.resolution` 指定宽高，例如 `832x480`。分隔符可用 `x`、`X` 或 `×`，宽高均为正整数。可用尺寸由目标机验收与 Bridge 配置决定。

单张 PNG 最大 16 MiB，每边最多 8192 像素，面积最多 3200 万像素。PNG 文件字节合计最大 32 MiB，HTTP 请求体另有 48 MiB 上限，成片最大 128 MiB。首尾帧分别对应第 0 帧和最后一帧的引导。

## 在目标 Comfy 主机部署

1. 在目标主机检出固定的 ComfyBridge 提交，执行 `uv sync --project ubuntu --locked --extra mcp --no-editable`。完整检出提供 Qwen 的 SDK 配置和快照，以及全部 Python 模块。Omni 的 API 执行图作为包数据安装。
2. 在主机维护独立私有配置。可把 `COMFY_BRIDGE_CONFIG` 指向绝对路径，并在 `scripts/mcp-service.sh` 的所有调用沿用它。配置 `data_dir` 为固定的部署数据路径。命令和日志由现有管理脚本记录。
3. 按目标卡填写 `omni.gpu_pci`，并将 `omni.enabled` 设为 `true`。给每个调用方设置一个不同的 Bearer 密钥文件。密钥文件须由 Bridge 运行用户拥有，权限为 `0600`，至少 32 个 ASCII 字符。只让可信内网客户端访问监听端口。

```toml
[gateway]
max_pending_tasks = 8

[gateway.client_tokens]
toonflow = "/path/to/private/toonflow.token"

[omni]
enabled = true
gpu_pci = "0000:03:00.0"
multiref_enabled = false
```

混合参考默认关闭。目标机验收通过后，把 `omni.multiref_enabled` 设为 `true`。省略 `[omni.output_dimensions]` 时，只受理默认尺寸。该表包含 `min_width`、`max_width`、`width_step`、`min_height`、`max_height`、`height_step` 六个正整数，两个轴各从其最小值按步长递增。范围须包含默认尺寸。正式实例升级前核对配置覆盖已上线的 768×448 首尾帧和 832×480 六图路径。

新提交超出启用尺寸返回 `400 invalid_request`。关闭能力前已经受理的等待任务，在派发检查时记为 `failed/workflow_unavailable`。已有回执、在途任务状态和已完成的成片仍可查询。

构建后的离线验收运行 `ubuntu/.venv/bin/python ubuntu/scripts/check.py`。人员确认原 ComfyUI 就绪后，管理 Bridge 用 `ubuntu/scripts/mcp-service.sh start`、`status`、`stop`、`restart`。切换版本前先处理在途任务，CLI 指定所检出的 `ubuntu/` 为 `--root`。使用 `scripts/comfyui-service.sh status` 复核当前实例的渲染就绪，并按版本涉及的工作流运行实机验收。

Omni 依赖目标 ComfyUI 已装的对应节点与模型权重、可读 AMD 温控和任务级取消。取片使用现有 `ffprobe`，缺少时使用配置中 ComfyUI 环境自带的 PyAV。包的依赖、工作流和代码从同一检出生成。

## 请求与恢复

所有原生请求使用 `Authorization: Bearer …`。提交还需 `Idempotency-Key`，为不超过 128 字符的字母、数字、点、下划线或短横线。以下 JSON 提交一个混合参考任务。仅使用首尾帧时，工作流填 `h3-omni-hybrid-v1`，输入传 `prompt`、`first_frame` 和 `last_frame`，也可指定 `resolution`。

```json
{
  "workflow": "h3-omni-multiref-hybrid-v1",
  "input": {
    "prompt": "The cube in <Picture 1> moves across a white surface.",
    "resolution": "832x480",
    "first_frame": "<PNG Base64>",
    "last_frame": "<PNG Base64>",
    "reference_images": ["<PNG Base64>"]
  }
}
```

混合参考的首尾帧占引导槽。迁移原工作流时，如需继续用 `<Picture 1>` 引用首帧，将首帧放入 `reference_images` 的第一项。同一 PNG 用在多个槽时只上传一次。

| 接口 | 响应 |
| --- | --- |
| `POST /api/v1/jobs` | 持久接单后返回 HTTP 202 和 `task_id`、`state`。同一调用方和幂等键的规范化输入相同时返回原任务。显式默认尺寸与省略尺寸等价。已占用的键遇到输入变化（如改变参考图顺序）返回 409。等待和运行任务达到配置上限时返回 429。 |
| `GET /api/v1/jobs` | 返回 `items` 和 `next_cursor`。支持 `limit`、`cursor`，或按精确的 `request_key` 找回丢失受理响应的任务。 |
| `GET /api/v1/jobs/{id}` | 返回已持久化状态，包括 `queued`、`dispatching`、`submitted`、`running`、`collecting`、`completed`、`failed`、`cancelled`、`unknown`。 |
| `POST /api/v1/jobs/{id}/cancel` | 取消等待派发的任务，保留任务记录。已进入派发返回 409。 |
| `GET /api/v1/jobs/{id}/result` | 取回 MP4 文件流。响应带 `X-Content-SHA256`，任务回执的 `result` 带字节数和哈希。 |

Bridge 按同一任务 ID 恢复。调用方断连后查询原 ID 或原幂等键。ComfyUI 明确拒绝校验时任务为 `failed/prompt_rejected`。提交状态不确定时观察原 prompt 的队列或历史，客户端可按原任务继续查。媒体转存和分镜归属由调用方处理。
