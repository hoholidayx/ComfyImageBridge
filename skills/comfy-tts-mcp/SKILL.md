---
name: comfy-tts-mcp
description: 用 ComfyImageBridge 的 Breeze 2 CPU 合成中英对白和旁白，写表演指导、试明确要求的笑声等发声标签，按任务 ID 续查并作为 WAV 附件交付。
---

# 用 Breeze 给对白配音

用户关心进度时，按原 ID 查 `tts_status`。从 `status_detail` 选取 CPU 队列前方数量、是否正在合成、已用时间等事实。只有 `eta.task` 有值时才转述预计剩余时间区间，`freshness=stale` 时说明上次确认时间。`next_action` 和 `poll_after_seconds` 用于安排取件或续查。旧服务可从已有时间戳计算已用时间。[查询字段](https://github.com/hoholidayx/ComfyImageBridge/blob/main/docs/task-status.md)

在已配置的 Bridge MCP 上发现 `tts_submit`、`tts_status`、`tts_result`。HTTP 和 SSH stdio 指向同一部署时，任务可以跨连接续查。找不到工具时先报告该实例未提供 TTS，不要启动 ComfyUI 或转用其他模型。

1. **对白与表演分开。** `text` 保留原字原标点；用与对白同语言的 `instruct` 说清两三处表演决定，例如「先是惊喜，转折时犹豫，末句放轻」。要默认读法可省略指导。只有用户明确要标签或已给带标签稿，才把 `[笑]` 等放进作为 `text` 的副本，不动原稿，也不塞进指导。需要准确标签、写法或经典试读例子时，读[表演指导与标签](references/breeze-performance.md)。
2. **先保存 ID 再提交。** 宿主为这次合成分配小写 UUID，和原会话、原参数一起保存。调用 `tts_submit`，使用默认 `breeze2-cpu`。想比较两种演法，用同一段原文和相同整数 seed、不同 instruct、两个新 UUID。省略 seed 时服务会为新任务选定一个，重连不会重抽。
3. **音色 ID 只占位。** v1 走模型无参考音、无固定音色选择的默认路径。若上层确需透传，可用 `voice_id` 登记，但不应用；不要传参考音频路径或承诺跨请求锁定声线。本 Skill 只用已配置的本地 Bridge，不私自改到 GPU 或 BreezeBlue 云端。权重（含 Q8 衍生）与自托管产物仅用于研究或非商业用途。
4. **断线不重抽。** 按原 ID 查 `tts_status`，排队或运行中就稍后再查；回执丢失时可原 ID、原参数重放。`request_conflict` 时核对原请求，不能换新 ID 偷偷重试。失败或过期就报任务 ID 与错误码，不报完成。
5. **交付的是可播放附件。** `completed` 后由宿主取原始 `tts_result`，先验 UUID、SHA-256 和 WAV，再以原会话和任务 ID 去重发送。Pi 的模型上下文可能只显示音频占位符，应只给它附件引用和必要元数据，不要回显 Base64 或服务器路径。只有宿主确认发出才可说「已发送」；仅已保存时应说「音频已就绪」。
