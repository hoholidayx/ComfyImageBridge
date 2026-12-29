---
name: comfy-image-mcp
description: 直连 Bridge MCP 生图、改图、用深度图控姿，或按任务号续查并取回 PNG。
---

# Bridge 图片 MCP

使用 Pi 图片插件时跟随插件的 Skill。下面是直连 MCP 的用法。

1. 每张新图生成一个小写 UUID 作 `request_id`，它也是 `task_id`。另一个必填项是 `prompt`。
2. 当场取图用 `image_generate`。多图编辑或后台生成用 `image_submit`，保存任务号。
3. 用 `image_status` 查原任务，按 `status_detail.next_action` 和 `poll_after_seconds` 跟进。完成后用 `image_result` 取图。已经拿到 PNG 就直接交付一次。

## 按需选参数

- 日常用默认 ChatR。指定原版 Qwen 时传 `model: "qwen-image-2.1"`。两者要快用 `preset: "fast"`，要精细用 `"quality"`。
- 快速出 2K 或换画风用 [H3 Image](references/h3-image.md)，传 `model: "minimax-h3-image"`，省略 `preset`。模型以当前工具枚举为准。
- `size` 可省略。要竖图可传 `9:16`，精确尺寸如 `1376x2048`，每边 64–2048 且为 32 的倍数。
- 文生图省略 `images`。编辑按顺序传纯 Base64 PNG，不带路径或 Data URL 前缀。ChatR 和 Qwen 最多 10 张，按 `<image1>` 起编号。H3 按 `<Picture 1>` 起编号，建议 1–4 张，实际上限看 `images` 说明。
- 用已知深度图控姿必须传 `pose_control: true`，仅用 `chatr-omni` v0.2 双图并写清各图作用。普通编辑省略，勿按张数判断。用 `pose_control_applied` 确认是否生效。[示例](references/qwen-uni.md#姿态参考深度图)

## 超时或失败

- 超时、断线、受理不确定时先查原任务。确认未找到才用原 ID、原参数和原图顺序重试。改参数或换图时用新 ID。
- 成功时从 MCP 图片内容块取 PNG。失败或过期时报告任务号和错误原因，不自动换模型、删图或重发。

[接入与异常处理](https://github.com/hoholidayx/ComfyImageBridge/blob/main/docs/mcp.md)
