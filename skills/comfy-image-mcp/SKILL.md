---
name: comfy-image-mcp
description: 用 ComfyImageBridge 的 MCP 选择 Qwen UNI 或 MiniMax H3 Image 进行文生图和有序参考图编辑，支持一次调用取回 PNG、后台提交和任务续查。
---

# ComfyImageBridge 生图

## 连接

使用宿主已配置的 MCP。可信内网可直连 `http://<Ubuntu 内网地址>:8787/mcp`，以实际部署端口为准。0.12.0 起，Ubuntu 宿主也可启动 `comfy-image-mcp --transport stdio --root <部署目录>`。两种传输共用任务 ID。通过工具发现查找 `image_generate`、`image_submit`、`image_status` 和 `image_result`，工具名可能带宿主配置的服务器前缀。

## 选择图片模型

查看 `image_submit` 或 `image_generate` 的 `model` 枚举，按用户要求选择。省略时使用 `qwen-image-2.1`。用户指定 MiniMax H3 图片时传 `model="minimax-h3-image"`。若该实例未列出此模型，向用户说明可用模型。

| 模型 | 档位与 seed | 参考图与自动画布 |
| --- | --- | --- |
| `qwen-image-2.1` | 默认 quality 40 步，fast 启用加速 LoRA 并运行 6 步。文生图默认 seed 0，编辑为每个新任务随机取值。 | 最多 10 张，用 `<image1>`、`<image2>` 指代。编辑跟随首图编码后的尺寸。 |
| `minimax-h3-image` | 两档均为原生 6 步。文生图和编辑均接受显式 seed，省略时为该任务随机一次。 | 按顺序用 `<Picture 1>`、`<Picture 2>`。编辑跟随首图，长边上限 2048，按 32 对齐。张数和编码像素预算由实例设置。 |

## 提交后继续会话

1. 调用 `image_submit` 前生成一个标准小写 UUID 作为 `request_id`，由宿主保存原会话、ID 及原始请求参数。每个任务生成一张 PNG，返回的 `task_id` 就是 `request_id`。
2. 传入 `prompt`，最多 8000 字符。文生图省略 `images` 或传空数组。编辑时，由宿主把 附件按用户指定的顺序编码成 PNG Base64 字符串放入 `images`。第一张作底图，在提示词中使用所选模型的位置标记。传 PNG 文件字节的编码，省去 Data URL 前缀、文件路径和链接。每张最多 20 MiB，编码前文件字节合计最多 32 MiB。
3. 默认 `size=auto`，文生图为 1024×1024。指定输出画布时使用 `宽x高`，例如 `1376x2048`，每边为 64–2048 且是 32 的倍数，也可用工具支持的比例。显式 `seed` 是无符号 64 位整数的十进制字符串。
4. 收到提交回执后告知用户任务已受理。宿主支持后台跟踪时，按原会话跟踪任务。只有交互式工具时，给出任务 ID 供后续查询。

## 一次调用取图

- 需要本次调用直接拿到 PNG，且工具列表提供 `image_generate` 时，使用与异步提交相同的参数和宿主保存的 `request_id`。默认等待 60 秒，可将 `wait_timeout_seconds` 设为 1–120 秒。宿主的 MCP 调用和 HTTP 读取超时都要比这段等待更长。
- H3 Image 在已验收的 RX 7900 XTX 上，1376×2048 双参考图约 1 分钟，8 张约 3 分钟。多图任务可直接用异步提交，按原 ID 取图。[实机耗时](https://github.com/hoholidayx/ComfyImageBridge/blob/main/docs/mcp-rollout.md)
- 需要后台交付，或实例只发现异步工具时，使用 `image_submit` 并按原 ID 续查。
- 成功时从 `ImageContent` 取得 PNG。`image_wait_timeout` 时用返回的 `task_id` 续查，连接中断时使用已保存的 `request_id`。`image_concurrency_limited` 可用原 ID 重试。

## 续查与交付

- 用原 `task_id` 调用 `image_status`。`completed` 后调用 `image_result`，从 MCP `ImageContent` 取得 PNG，按响应的 `sha256` 校验，由宿主保存附件。用原会话和任务 ID 去重，取得 PNG 后交付。
- 连接中断或提交应答丢失时，先查原任务 ID。若返回 `task_not_found` 且仍需提交，沿用同一 UUID 和原参数（含参考图字节和顺序）。`submission_uncertain` 时在有界等待内查原 ID，超时后保留该 ID 供续查。`request_conflict` 时核对保存的原请求，只有用户打算发起新任务时才生成新 UUID。
- `result_not_ready` 时继续查状态。`queue_full` 可稍后用原 ID 重试。`worker_unavailable` 时由运维检查 Bridge，`backend_unavailable` 时检查 ComfyUI 就绪。`h3_image_unavailable` 时检查 H3 模型和节点。`failed`、`expired` 或 `result_expired` 时报告状态及可用错误信息。

[MCP 参数、宿主示例与验收脚本](https://github.com/hoholidayx/ComfyImageBridge/blob/main/docs/mcp.md)

## H3 Omni 视频

由已配置原生 HTTP 凭据的宿主调用 `/api/v1/jobs`。提交前保存 `Idempotency-Key`，断线后用原任务 ID 或 `request_key` 续查。按部署确认尺寸与素材能力。需要音频或视频参考时，先核对目标已放行该能力，再用混合参考入口提交首尾帧、一张参考图及独立 WAV、无声 MP4 中的一项或两项，输出使用 768×448。[原生任务接口与素材要求](https://github.com/hoholidayx/ComfyImageBridge/blob/main/docs/native-jobs.md)
