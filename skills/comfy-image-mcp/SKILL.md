---
name: comfy-image-mcp
description: 使用 ComfyImageBridge 的 image_submit、image_status 和 image_result 文生图、按有序参考图编辑、续查异步任务并取回 PNG。
---

# ComfyImageBridge 生图

## 连接

使用宿主已配置的 Streamable HTTP MCP。直连时在可信内网使用 `http://<Ubuntu 内网地址>:8787/mcp`，以实际部署端口为准，无需凭据。通过工具发现找到 `image_submit`、`image_status` 和 `image_result`，工具名可能带宿主配置的服务器前缀。H3 Omni 视频使用带 Bearer 认证的原生 `/api/v1/jobs`。[原生视频接口](https://github.com/hoholidayx/ComfyImageBridge/blob/main/docs/native-jobs.md)

## 提交后继续会话

1. 调用 `image_submit` 前生成一个标准小写 UUID 作为 `request_id`，由宿主保存原会话、ID 及原始请求参数。每个任务生成一张 PNG，返回的 `task_id` 就是 `request_id`。
2. 传入 `prompt`，最多 8000 字符。文生图省略 `images` 或传空数组。编辑时，由宿主把 1–10 张附件按用户指定的顺序编码成 PNG Base64 字符串放入 `images`。第一张作底图，后续用 `<image2>` 等位置标记引用。传 PNG 文件字节的编码，省去 Data URL 前缀、文件路径和链接。每张最多 20 MiB，编码前文件字节合计最多 32 MiB。
3. 默认 `preset=quality`，40 步且关闭加速 LoRA。快速草稿可用 `fast`，6 步且启用加速 LoRA。默认 `size=auto`，文生图为 1024×1024，编辑按第一张图经工作流处理后的尺寸出图。显式尺寸用 `宽x高`，每边为 64–2048 且是 32 的倍数，也可用工具支持的比例。文生图的 `seed` 用无符号 64 位整数的十进制字符串，默认 `"0"`。每个新的编辑任务会选随机 seed。
4. 收到提交回执后告知用户任务已受理。宿主支持后台跟踪时，按原会话跟踪任务。只有交互式工具时，给出任务 ID 供后续查询。

## 续查与交付

- 用原 `task_id` 调用 `image_status`。`completed` 后调用 `image_result`，从 MCP `ImageContent` 取得 PNG，按响应的 `sha256` 校验，由宿主保存附件。用原会话和任务 ID 去重，取得 PNG 后交付。
- 连接中断或提交应答丢失时，先查原任务 ID。若返回 `task_not_found` 且仍需提交，沿用同一 UUID 和原参数（含参考图字节和顺序）。`submission_uncertain` 时在有界等待内查原 ID，超时后保留该 ID 供续查。`request_conflict` 时核对保存的原请求，只有用户打算发起新任务时才生成新 UUID。
- `result_not_ready` 时继续查状态。`queue_full` 可稍后用原 ID 重试。`backend_unavailable` 时告知用户后端未就绪，交运维检查。`failed`、`expired` 或 `result_expired` 时报告状态及可用错误信息。

[MCP 参数、宿主示例与验收脚本](https://github.com/hoholidayx/ComfyImageBridge/blob/main/docs/mcp.md)
