---
name: comfy-video-mcp
description: 通过 ComfyBridge HTTP MCP 用 H3 Omni 或 DWD 生成视频，选择参考图和引导帧，分段续拍、合片、查询任务或下载 MP4。
---

# 直接生成 H3 视频

局域网直连只需 Bridge 地址，无需密钥。宿主负责读文件、编码素材和下载成片。调用 `tools/list`，用 `video_capabilities` 传 `{}` 查询当前实例。旧版缺少此工具时由宿主调用同一 Bridge 的 `GET /api/v1/video/capabilities`。按返回的 `models`、`default_model` 和各模型 `modes` 选择。

## 选模型和素材

日常有声短片优先用普通 Omni。只用首帧、尾帧或两者时，可选 DWD 快速试动作或生成静音单片。需要沿用同一镜头分段续拍或指定中间画面时，选下方的静音连续镜头。切换场景或机位时另起一镜。用户明确指定的模型和素材优先。

“让这张图动起来”用 `first_frame` 保留开场构图。“用这个角色另拍”用 `reference_images`，让模型安排开场。只要求结尾姿势时可用 `last_frame`，若希望明显位移，建议再给不同的起始画面。

| 用户意图 | `video_submit` 参数 |
| --- | --- |
| 单首帧、单尾帧、首尾过渡 | 默认 Omni，填 `first_frame`、`last_frame` 或两者。 |
| 纯参考图、首尾帧配参考图 | 选支持 `references` 或 `mixed` 的 `minimax-h3-omni`。按顺序填 `reference_images`，最多 9 张。提示词中 `<Picture 1>` 指数组第一张，首尾帧另占引导槽。 |
| 指定两步快速 DWD | 显式传 `model: "minimax-h3-dwd"`，至少一张引导帧。独立参考素材与 DWD 冲突时说明限制，保留全部素材等待用户选择。 |
| 要求静音 | DWD 传 `generate_audio: false`。Windows 普通 Omni 只交付有声视频。 |

Windows 普通片可传 `duration`（秒，大于 0 且最多 10）或 `frames`（整数 1–240），二选一。两项都省略时默认 124 帧。按 24 fps 向上对齐到 5 + 17k 帧，原长交付，不裁剪。5 秒交付 124 帧，10 秒交付 243 帧（10.125 秒）。以回执 `frames`、`duration` 报告实际长度，别把请求秒数当成成片长度。未经确认不缩短、降档或删图。暂不提供局部重拍。

Windows 默认生成 32 kHz 立体声。只需图片即可生成声音。普通片省略 `mode` 和 `target_frames`。实例没有默认模型时需明确传 `model`。

Windows 普通视频默认按画幅生成约 480p 样片。Omni 和 DWD 都可自定义宽高，成片每帧最多 921,600 像素，例如 720×1280、960×960 或 1536×600。预设只作建议。只指定画幅传 `aspect_ratio`，否则依次按首帧、尾帧、第一张独立参考图推断。显式 `resolution` 优先。Bridge 保留原图、槽位和顺序。单张超过 921,600 像素、预计超过 600 秒或缺少耗时实测时只提示，继续受理。转述 `source_over_pixels`、`source_below_hd`、`estimated_over_budget` 或 `timing_unverified`，已受理任务沿用原任务号。

## 逐段续写同一镜头

用户要分段续拍或用图片引导中间画面时，先确认 Omni 的 `continuation.enabled` 为真。连续镜头只交付静音 MP4。普通视频省略 `continuation`。

优先在动作转折点设关键帧。关键帧会引导主体的位置、大小和构图。固定机位只让主体横移时，保持背景不变、主体占画面的比例一致。要表现镜头推近或拉远，可让主体在相邻关键帧中逐渐变大或变小。审片时核对落点、大小和接缝。

1. 用 `video_submit` 传新 `request_id`、提示词、参考图或帧图和 `continuation: {"action":"start"}`。0.37.0 起无需首帧。能力表有 `continuation.keyframes` 时，可在每段顶层传 `keyframes: [{"frame":25,"image":"<Base64 PNG>"}]`。本段成片从第 1 帧计，第 25 帧对应 1 秒。每帧一张，位置只在本段生效。保存 `chain_id`、`segment_id`、`task_id`。
2. 用 `video_status` 和 `video_result` 取片审看。续写时换新请求号和提示词，传 `continuation: {"action":"extend","chain_id":"…","parent_segment_id":"…"}`。续拍省略首帧，画幅与参考图默认继承。若能力表有 `continuation.last_frame`，每段都可在顶层传 `last_frame` 引导本段结尾，能和参考图同用。要换候选就从同一父段另开新请求。断线重查原任务。
3. 拍末段时在 `continuation` 里加 `last_clip: true`。确认选段后用 `video_finalize` 传新 `request_id`、`chain_id` 和从首段到末段的有序 `segment_ids`。成功后整链不能续写。用返回的任务号取成片，按实际帧数和时长汇报。

## 提交示例

宿主为每条新片生成并保存全实例唯一的 `request_id`，建议使用 UUID，用纯 Base64 PNG 替换占位内容。省略未使用的可选字段。以下三例各调用一次 `video_submit`。

默认 Omni 首帧竖屏视频。

```json
{
  "request_id": "demo-first-01",
  "prompt": "蓝色小机器人抬手挥动，镜头缓慢推进。",
  "first_frame": "FIRST_PNG_BASE64",
  "aspect_ratio": "9:16"
}
```

DWD 双帧、指定尺寸、静音。

```json
{
  "request_id": "demo-dwd-02",
  "model": "minimax-h3-dwd",
  "prompt": "蓝色方块平稳滑向画面右侧，保持固定机位。",
  "first_frame": "FIRST_PNG_BASE64",
  "last_frame": "LAST_PNG_BASE64",
  "resolution": "576x1024",
  "generate_audio": false
}
```

Omni 纯参考图。

```json
{
  "request_id": "demo-refs-03",
  "model": "minimax-h3-omni",
  "prompt": "让 <Picture 1> 的机器人走进 <Picture 2> 的白色展厅。",
  "reference_images": ["ROBOT_PNG_BASE64", "HALL_PNG_BASE64"]
}
```

## 续查和交付

1. 保存提交回执返回的 **`task_id`**。它与幂等键 `request_id` 分开保存。受理后按 `actual_resolution` 报告成片尺寸，按 `render_resolution`、`render_adjustment` 和 `warnings` 解释内部网格及素材调整。
2. 用 `video_status` 传 `{"task_id":"返回的任务 UUID"}`。按 `status_detail.next_action` 和 `poll_after_seconds` 续查。整单剩余时间看 `eta.task`。遇到 `inspect` 或 `stop` 时保留原任务号并报告状态。慢速标记只用于提示耗时。
3. `completed` 后用同一 `task_id` 调 `video_result`。由宿主从 Bridge 服务根地址拼接 `download_path`，直接 GET 下载，核对 `bytes` 和 `sha256` 后交付可打开的 MP4。
4. 受理响应丢失时由宿主查询 `GET /api/v1/jobs?request_key=...`。同键返回多个旧任务时按原 `task_id` 核对。重放须沿用原键、模型、参数和素材顺序。已取得任务号时按原号续查，下载中断只需重新取片。
5. 参数错误看 `details.field`。成片像素超限时说明 `details.limits` 和 `details.suggested_resolution`，确定新尺寸后用新键提交。
