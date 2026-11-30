---
name: comfy-image-mcp
description: 通过已配置的 ComfyImageBridge MCP 生成或编辑图片，恢复已有生图任务并取回 PNG。适用于使用文字提示或有序参考图的请求。
---

# ComfyImageBridge 生图

使用宿主已连接的 Bridge MCP 工具。工具名在部分客户端会带服务器前缀，按工具发现结果调用 `image_submit`、`image_status` 和 `image_result`。

## 提交后继续会话

1. 用 `image_submit` 提交一次任务，每个任务生成一张 PNG。宿主在调用前生成标准小写 UUID 作为 `request_id`，保存原会话和请求参数。收到的 `task_id` 与 `request_id` 相同。
2. 文生图传 `prompt` 即可。编辑由宿主将附件转为有序 PNG base64，第一张是底图，其余可在提示词里用 `<image2>` 等标记引用。保留参考图顺序，避免把文件路径或 URL 填进 `images`。默认 `quality`，需要快速草稿时用 `fast`。默认 `size=auto`，文生图为 1024×1024，编辑跟随第一张参考图经工作流处理后的尺寸。仅文生图的显式 `seed` 控制执行，使用十进制字符串。
3. 收到入队回执后告诉用户任务已提交，继续当前会话。若宿主支持后台任务，交给它按原会话跟踪。仅有交互式工具时，返回任务 ID，后续按需查询。

## 续查与交付

- 用原 `task_id` 调用 `image_status`。`completed` 时调用 `image_result`，由宿主保存 MCP 的 PNG 附件，并在原会话用附件引用交付。同一会话中的同一任务只投递一次。
- 连接中断或提交应答丢失时，先查原任务 ID。若查不到且仍需提交，使用同一 UUID 和完全相同的参数重试。`submission_uncertain` 时继续按原 ID 做有界查询，避免生成重复任务。
- `queue_full` 可稍后重试。`backend_unavailable` 表示渲染后端尚未就绪，告知用户当前状态。`failed` 或 `expired` 时报告状态及可用错误信息。仅在取到实际附件后确认已出图。
