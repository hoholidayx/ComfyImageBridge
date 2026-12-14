---
name: comfy-image-mcp
description: 用 ComfyImageBridge MCP 的 Qwen UNI（默认 ChatR 90K）或 MiniMax H3 Image 文生图、按参考图编辑、生成 2K PNG，或在超时和断线后按任务 ID 续查、取图。
---

# ComfyImageBridge 生图

## 发现工具并选择工作流

在宿主已配置的 MCP 连接上调用 `tools/list`，查找 `image_generate`、`image_submit`、`image_status` 和 `image_result`。宿主可能为工具名添加服务前缀。HTTP 与 Ubuntu stdio 连接到同一部署时共用任务 ID。

从实际提交工具的 `inputSchema.properties.model.enum` 确认模型。按下表读取所选工作流的说明，再组织请求。用户指定的模型未列出时，告知当前可用模型，让用户决定是否换用。

| 用户要做什么 | 模型与说明 |
| --- | --- |
| 用 ChatR 90K、Qwen UNI 出图或编辑，或未指定模型 | 默认 `qwen-image-2.1`。见 [Qwen UNI 的档位、画布与参考图](references/qwen-uni.md)。 |
| 用 MiniMax H3 生成或编辑静态图片 | 显式传 `minimax-h3-image`。见 [H3 Image 的参考图预算、2K 画布与实测速度](references/h3-image.md)。 |
| 用 H3 Omni 生成视频 | 通过已配置独立 Bearer 凭据的宿主调用原生 `/api/v1/jobs`。见 [视频接口与素材要求](https://github.com/hoholidayx/ComfyImageBridge/blob/main/docs/native-jobs.md)。 |

## 选择档位

- 查看两个提交工具的 `inputSchema.properties.preset.enum`。常规 Qwen 请求省略 `preset`，让服务端选择部署默认档。当前 Windows 默认用 ChatR 90K 8 步。用户点名 ChatR 时显式传 `preset="chatr"`，模型名仍为 `qwen-image-2.1`。工具未列出该档位时先报告不支持。
- 仅在用户明确要原版时用 `fast` 或 `quality`。这两个值会切换回原版 UNI。H3 Image 不支持 `chatr`，省略档位时用 H3 自己的默认值。
- 重试保留原 ID、模型、参数和附件顺序。原请求省略的档位继续省略，服务会沿用已受理的档位。改模型或改档位需要新任务。

## 准备与提交

1. 每个新任务出一张 PNG。宿主在调用前生成标准小写 UUID 作为 `request_id`，保存原会话、ID、参数和有序附件引用。返回的 `task_id` 就是该 UUID。
2. `prompt` 为 1–8000 字符。文生图省略 `images` 或传空数组。编辑时首图作底图，其余素材按提示词的引用顺序排列。宿主读取 PNG 文件字节，逐张转为纯 Base64 字符串放进 `images`，去掉 Data URL 前缀。每张最多 20 MiB、每边最多 8192 像素、面积最多 3200 万像素。PNG 文件合计最多 32 MiB，单条 stdio 输入或 HTTP 请求体上限为 48 MiB。
3. `size` 默认 `auto`，文生图为 1024×1024。精确画布采用 `宽x高`，例如 `1376x2048`，每边 64–2048 且可被 32 整除。比例支持 `1:1`、`2:3`、`3:2`、`3:4`、`4:3`、`9:16`、`16:9`、`21:9`。显式 `seed` 使用 uint64 十进制字符串。
4. 需要当场取图时用 `image_generate`。默认等待 60 秒，`wait_timeout_seconds` 可设为 1–120 秒，宿主调用及传输超时须留出额外时间。后台交付、多参考图或预计超出等待窗口时用 `image_submit`。收到受理回执后保存并告知任务 ID。

## 续查与交付

用户询问进度或宿主跟踪任务时，查看 `image_status` 回执的 `status_detail`。从 `phase`、`queue.scope/ahead`、`progress` 和 `timing` 选取相关事实转述。采样 3/8 步只描述采样。回答还要多久时优先读 `eta.task`，只有 `eta.phase` 时指明阶段。观测陈旧时用“上次确认”的措辞。根据 `next_action` 和 `poll_after_seconds` 安排续查，旧服务沿用原间隔。[字段与示例](https://github.com/hoholidayx/ComfyImageBridge/blob/main/docs/task-status.md)

- 遇到 `image_wait_timeout` 或断线，使用保存的 UUID 调用 `image_status`。返回 `task_not_found` 且仍需提交时，用原 ID 和相同生图参数重放，包括原始 PNG 字节和顺序。`request_conflict` 时核对保存的请求。用户发起另一项生成时才分配新 ID。
- `submission_uncertain` 表示后端受理情况待查，按原 ID 在服务查证窗口内轮询，超时后保留 ID 供后续查询。`result_not_ready` 时继续查状态。`queue_full` 或 `image_concurrency_limited` 可稍后按原 ID 重试。
- `completed` 后调用 `image_result`。它与成功的 `image_generate` 都在 `content` 中返回 `type=image`、`mimeType=image/png` 的条目。宿主解码其 `data`，核对 `structuredContent.sha256` 后保存 PNG，以原会话 ID 和任务 ID 去重交付。只能在当前对话调用工具时，保留任务 ID 供下次取图。
- `worker_unavailable` 时请运维检查 Bridge worker，`backend_unavailable` 时检查 ComfyUI 就绪状态。遇到 `failed`、`expired` 或 `result_expired`，报告任务 ID 和实际错误码。`output_invalid` 或 `output_unavailable` 需要检查产物和 worker 日志。
- `external_gpu_busy` 表示目标 GPU 有外部活动。已获得任务 ID 时先用原 ID 查询，仍在执行即可继续取图。`thermal_stop` 表示 ComfyUI 已确认温控中断，向用户报告原任务 ID 和错误码。

[MCP 接入与宿主示例](https://github.com/hoholidayx/ComfyImageBridge/blob/main/docs/mcp.md)
