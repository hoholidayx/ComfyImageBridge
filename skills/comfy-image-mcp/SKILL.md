---
name: comfy-image-mcp
description: 用 ComfyImageBridge MCP 的 ChatR Omni、原版 Qwen Image 2.1 UNI 或 MiniMax H3 Image 文生图、按参考图编辑、用深度图控制姿态、生成 2K PNG，或在超时和断线后按任务 ID 续查、取图。
---

# ComfyImageBridge 生图

## 发现工具并选择工作流

在宿主已配置的 MCP 连接上调用 `tools/list`，查找 `image_generate`、`image_submit`、`image_status` 和 `image_result`。宿主可能为工具名添加服务前缀。HTTP 与 Ubuntu stdio 连接到同一部署时共用任务 ID。

本 Skill 适用于直接调用 Bridge MCP。Pi 的 pi-image-generation 插件封装了提交、续查和取图，使用插件时无需重复注册 MCP。直接接入 Pi 时工具名前缀通常为 `mcp__comfybridge__`。先核对两个提交工具的 `inputSchema.properties.model.enum` 和 `preset.enum`。用户指定的组合不可用时，说明限制，不擅自更换模型。

| 用户要做什么 | 模型与说明 |
| --- | --- |
| ChatR Omni 或未指定模型 | `chatr-omni`，未指定时可跟随服务端默认值。见[采样和参考图说明](references/qwen-uni.md)。 |
| 明确要用深度图控制姿态 | 部署须使用 ChatR Omni v0.2，恰好两张参考图。由调用方显式传 `model: "chatr-omni"` 和 `pose_control: true`。[姿态深度图用法](references/qwen-uni.md#姿态参考深度图) |
| 原版 Qwen UNI | `qwen-image-2.1`。见[采样和参考图说明](references/qwen-uni.md)。 |
| 用 MiniMax H3 生成或编辑静态图片 | 显式传 `minimax-h3-image`。见 [H3 Image 的参考图预算、2K 画布与实测速度](references/h3-image.md)。 |
| 生成 H3 视频 | 使用配置了原生 Bearer 凭据的 HTTP MCP，调用 `video_submit`、`video_status` 和 `video_result`。目标实例启用 Omni 时默认使用 `minimax-h3-omni`。两步帧引导视频须显式传 `minimax-h3-dwd`。见 [视频工具与素材要求](https://github.com/hoholidayx/ComfyImageBridge/blob/main/docs/mcp.md#视频工具)。 |

## 选择档位

- ChatR 的 `fast` 为 8 步 Turbo，`quality` 为 35 步非加速。原版 UNI 的 `fast` 为 6 步，`quality` 为 40 步。省略档位时 ChatR 走 `fast`，H3 Image 走 `quality`。原版 UNI 的默认档位以当前部署的 `tools/list` 说明为准。
- 重试保留原 ID、模型、参数和附件顺序。省略模型或档位均按服务默认值解析。改模型或改档位需要新任务。

## 准备与提交

1. 每个新任务出一张 PNG。宿主在调用前生成标准小写 UUID 作为 `request_id`，保存原会话、ID、参数和有序附件引用。返回的 `task_id` 就是该 UUID。
2. `prompt` 为 1–8000 字符。文生图省略 `images` 或传空数组。编辑时按提示词引用顺序排列素材。宿主读取 PNG 文件字节，逐张转为纯 Base64 字符串放进 `images`，去掉 Data URL 前缀。每张最多 20 MiB、每边最多 8192 像素、面积最多 3200 万像素。PNG 文件合计最多 32 MiB，单条 stdio 输入或 HTTP 请求体上限为 48 MiB。
3. `size` 默认 `auto`，文生图为 1024×1024。精确画布采用 `宽x高`，例如 `1376x2048`，每边 64–2048 且可被 32 整除。比例支持 `1:1`、`2:3`、`3:2`、`3:4`、`4:3`、`9:16`、`16:9`、`21:9`。显式 `seed` 使用 uint64 十进制字符串。
4. 需要当场取图时用 `image_generate`。默认等待 180 秒（3 分钟），`wait_timeout_seconds` 可设为 1–180 秒，宿主调用及传输超时须留出额外时间。后台交付、多参考图或预计超出等待窗口时用 `image_submit`。收到受理回执后保存并告知任务 ID。

需要用已知深度图控制姿态时，先用 `tools/list` 确认工具公开了 `pose_control`，再显式传 `"pose_control": true`。Bridge 不识别深度图，普通编辑即使有两张或更多图也可以省略开关。

- ChatR Omni v0.2 恰好两张参考图时，`fast` 和 `quality` 均支持 PoseStudio。深度图可放第 1 或第 2 张，按实际顺序在提示词中指明姿态和人物各取自哪张图。换序时同步更新编号并使用新任务 ID。
- 三张或更多参考图会依序参与普通编辑，`pose_control: true` 会被忽略。即使深度图在第 2 或第 3 张，也按普通编辑说明结果。用户明确需要 PoseStudio 且提供了额外参考图时，说明当前只支持两张。

[图片编号示例与实测结论](references/qwen-uni.md#姿态参考深度图)

## 续查与交付

用户询问进度或宿主跟踪任务时，查看 `image_status` 回执的 `status_detail`。从 `phase`、`queue.scope/ahead`、`progress` 和 `timing` 选取相关事实转述。采样 3/8 步只描述采样。回答还要多久时优先读 `eta.task`，只有 `eta.phase` 时指明阶段。观测陈旧时用“上次确认”的措辞。根据 `next_action` 和 `poll_after_seconds` 安排续查。[字段与示例](https://github.com/hoholidayx/ComfyImageBridge/blob/main/docs/task-status.md)

- 遇到 `image_wait_timeout` 或断线，使用保存的 UUID 调用 `image_status`。返回 `task_not_found` 且仍需提交时，用原 ID 和相同生图参数重放，包括原始 PNG 字节和顺序。`request_conflict` 时核对保存的请求。用户发起另一项生成时才分配新 ID。
- `submission_uncertain` 表示后端受理情况待查，按原 ID 在服务查证窗口内轮询，超时后保留 ID 供后续查询。`result_not_ready` 时继续查状态。`queue_full` 或 `image_concurrency_limited` 可稍后按原 ID 重试。
- `completed` 后调用 `image_result`。它与成功的 `image_generate` 都在 `content` 中返回 `type=image`、`mimeType=image/png` 的条目。宿主解码其 `data`，核对 `structuredContent.sha256` 后保存 PNG，以原会话 ID 和任务 ID 去重交付。只能在当前对话调用工具时，保留任务 ID 供下次取图。
- `worker_unavailable` 时请运维检查 Bridge worker，`backend_unavailable` 时检查 ComfyUI 就绪状态。遇到 `failed`、`expired` 或 `result_expired`，报告任务 ID 和实际错误码。`output_invalid` 或 `output_unavailable` 需要检查产物和 worker 日志。
- `external_gpu_busy` 表示目标 GPU 有外部活动。已获得任务 ID 时先用原 ID 查询，仍在执行即可继续取图。`thermal_stop` 表示 ComfyUI 已确认温控中断，向用户报告原任务 ID 和错误码。

[MCP 接入与宿主示例](https://github.com/hoholidayx/ComfyImageBridge/blob/main/docs/mcp.md)


## H3 视频

- 从 `GET /api/v1/video/capabilities` 确认目标实例启用的模型、尺寸与素材。Windows 的 Omni 普通视频默认有声，支持首尾帧与独立参考。DWD 固定两步，接受首帧 PNG、尾帧 PNG 或两帧。显式选 DWD 时，省略 `generate_audio` 或传 `true` 会生成 32 kHz 立体声音轨。需要静音 MP4 时传 `false`。独立参考素材使用支持该输入的 Omni 路线。
- Omni 的三个参考数组可省略或传 `[]`。用户未指定输出尺寸时，按目标画幅试跑约 480p。明确指定宽高时，启用实测预算的 Omni 和 0.28.0 起的 DWD 均可传自定义 `resolution`。预设与自定义尺寸由所选模型的实测预算放行。超限时读 Bridge 的尺寸建议，按回执说明成片尺寸、内部渲染调整和慢速状态。
- 宿主为提交生成稳定的 `request_id`，从回执保存 `task_id`。按原样重试提交。改模型或音频开关时用新请求 ID。任务 `completed` 后调用 `video_result`，用连接中的同一 Bearer 凭据从 `download_path` 下载并校验 MP4。
