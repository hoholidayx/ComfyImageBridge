# ComfyBridge 原生任务接口

启用[七天清理](media-retention.md)的 Windows 实例从任务完成时起保留视频 7 天。需要长期使用时请另存成片。过期后状态为 `expired`，错误码为 `result_expired`，用原幂等键重试不会重新生成。新版直接取片也返回 HTTP 409 和 `result_expired`。0.34.1 的旧取片入口会返回 `result_not_ready`，遇到此响应请先查询原任务状态，已过期时停止等待。

原生服务和 `/mcp` 共用 Bridge 监听端口。H3 Omni 和 H3 DWD 共用原生任务队列、GPU 派发和结果验证。调用前核对目标实例的工作流开关和已放行尺寸。Qwen UNI 生图见 [MCP 接入](mcp.md)。

## H3 Motion Context

仅在 `GET /api/v1/video/capabilities` 的 `models["minimax-h3-omni"].continuation.enabled` 为真时使用。向 `POST /api/v1/jobs` 提交 `workflow: "h3-omni-motion-v1"`，`input` 使用[首段和续段示例](h3-motion-context.md#发现与提交)去掉 `request_id`、`model` 后的字段。幂等键放在 `Idempotency-Key`，与 MCP 共用。收尾也走同一地址和工作流，替换示意 ID 后传下列请求。

```json
{"workflow":"h3-omni-motion-v1","input":{"continuation":{"action":"finalize","chain_id":"<链 ID>","segment_ids":["<首段 ID>","<末段 ID>"]}}}
```

用返回的 `task_id` 按普通任务查询和取片。单段与成片均为静音 MP4。每段的 `frames` 为实际交付帧数，`sampling_frames` 包含上下文。起拍可只给参考图或任意一张帧图。用 `input.keyframes` 传多项 `{"frame":25,"image":"<Base64 PNG>"}`，帧号从本段成片第 1 帧计，含首尾帧在内每帧只给一张。每段可在 `input.last_frame` 传一张 Base64 PNG 引导本段结尾，参考图仍可继承或替换。续段省略首帧。末段须标记 `continuation.last_clip=true`。收尾成功关闭整链，后续可下载但不能继续拍。

## 可信局域网接入

能访问 Bridge 的客户端都可直接查询能力、提交任务、列出视频历史、下载已完成的 MP4，也可以取消等待派发的任务。旧 `Authorization` 头会被忽略。图片用 `image_result` 取 PNG，视频用 `GET /api/v1/jobs/{task_id}/result` 取 MP4。

升级到 0.30.0 时先切换 Bridge，再更新调用方。新服务不读取 `[gateway.client_tokens]` 指向的文件，保留旧配置和文件可供回滚。无密钥的新版调用方不能直接连接要求认证的旧视频接口。

每个新视频使用独立请求键，建议生成 UUID。所有客户端共享同一组键。旧库中若有多个客户端曾使用同一键，按键查询会列出全部匹配任务，重放返回 `409 request_conflict`。用原任务 ID 查状态或取片，避免选错结果。

## 工作流

| 工作流 | 输入 |
| --- | --- |
| `h3-omni-hybrid-v1` | 首帧、尾帧或两帧。提供的帧兼作 `<Picture 1>`，两帧齐全时由首帧承担。 |
| `h3-omni-multiref-hybrid-v1` | 1–9 张有序参考图，首帧和尾帧可选。启用音视频时，参考图或参考视频至少有一种。 |
| `h3-omni-retake-v1` | 一张主体或中间参考图、一段完整选区视频、可选 WAV。通过独立的已验收档位启用。 |
| `h3-dwd-fl2va-v1` | Windows 首帧、尾帧或两帧 PNG，2 步，默认 124 帧、24 fps，默认有声 MP4。独立启用。 |

前两个工作流默认输出 124 帧、24 fps 的 MP4。通过 `input.resolution` 指定正整数宽高，例如 `576x1024`，分隔符可用 `x`、`X` 或 `×`。

### Windows 普通视频

0.31.0 起，启用实测资源档位的 Omni 与 DWD 在原生 `input` 或 MCP `video_submit` 中可传 `duration`（秒，大于 0 且最多 10）或 `frames`（整数 1–240），二选一。两项都省略时默认 124 帧。按 24 fps 向上对齐到 5 + 17k 帧，原长交付，不裁剪。5 秒交付 124 帧，10 秒交付 243 帧（10.125 秒）。

| 请求 | requested_frames | frames | duration（秒） |
| --- | ---: | ---: | ---: |
| 省略 | 124 | 124 | 5.166667 |
| `frames: 48` | 48 | 56 | 2.333333 |
| `duration: 5` | 120 | 124 | 5.166667 |
| `duration: 10` | 240 | 243 | 10.125 |

秒数先乘 24，向上取整为请求帧数。同一幂等键可用等价请求帧数重试，更改请求帧数须换键。能力中的 `frames` 是默认值，`max_frames` 和 `max_duration` 是请求上限，`frame_grid` 说明交付规则。受理和状态中的 `frames` 是实际交付帧数。时长只影响估时，不降低可选成片尺寸。局部重拍暂不开放。

Windows 实测路线的首帧和尾帧各占一个可选槽。Omni 独立参考图最多 9 张，所有图片合计最多 11 张。Bridge 保留原图、槽位和顺序。单张超过 921,600 像素、预计超过 600 秒或缺少耗时实测时只提示，继续受理。

| 调用方式 | 输出 |
| --- | --- |
| 省略 `resolution` | 约 480p。可传 `input.aspect_ratio` 指定画幅，缺省按首帧、尾帧、第一张参考图依次推断。16:9、9:16、1:1 分别为 864×486、486×864、480×480。 |
| 明确传 `resolution` | 宽高优先。每边至少 32 像素，每帧最多 921,600 像素，不限制为预设或 1280 长边。MP4 奇数边就近对偶，回执说明调整。 |

例如 720×1280、960×960、1536×600 均为 921,600 像素。720×1280 内部使用 736×1280 网格，按最终成片面积校验。即使请求 10 秒，仍按网格交付 243 帧，不减帧、不降档。

Windows 两条普通视频工作流默认交付带 H3 生成音轨的 MP4。只提交图片即可收到可解码的 32 kHz 立体声。音视频参考输入的支持范围由部署单独决定。

通过 `GET /api/v1/h3-omni/capabilities` 读取规格。受理与状态回执中，`image_sizes`、`prepared_pixels` 按原图各槽位统计，`conditioning_pixels` 和 `render_pixel_frames` 反映模型编码与渲染开销。Omni 根据这三项查同方向的标定记录，DWD 单独按渲染工作量估时。超过 180 秒标慢速，完成后按实际耗时标记。未覆盖的组合没有可靠的 `estimated_seconds`，提示 `timing_unverified`。预计超过 600 秒提示 `estimated_over_budget`。二者都不会拒绝或自动中止任务。

成片像素超限时 Omni 返回 `400 invalid_request`，DWD 返回 `400 resolution_unavailable`。`error.details.limits.output_pixels` 给出申请值和上限，`suggested_resolution` 提供接近原画幅的建议，如 1024×1024 可改为 960×960。确认修改后再用新幂等键提交。[Windows 实测记录](../windows/README.md)

### Windows H3 DWD 帧引导视频

显式选择 MCP 模型 `minimax-h3-dwd` 或原生工作流 `h3-dwd-fl2va-v1`。提交 `prompt`，在纯 Base64 PNG 字段 `first_frame` 和 `last_frame` 中至少提供一个。两者齐全时分别引导第 0 帧和最后一帧。独立图片、音频与视频参考由启用对应能力的 Omni 工作流处理。

DWD 固定 2 步、24 fps，默认 124 帧。原生 `input.generate_audio` 和 MCP `generate_audio` 接受布尔值。省略或传 `true` 时从同一次采样的音频 latent 解码 32 kHz 立体声音轨，取片时验证其可解码。传 `false` 时跳过音频解码并验证 MP4 没有音轨。受理与状态回执返回实际使用的 `generate_audio`。改变音频开关须使用新幂等键。重放 0.26.0 中已经受理的 DWD 静音请求时，保留原键及原参数并明确传 `false`。

DWD 与 Omni 共用上述尺寸规则。省略 `resolution` 时按显式 `aspect_ratio` 或第一张可用引导帧推断画幅。`18:32` 与 `9:16` 等价，也可传 `4:3`。

能力接口的 `profiles` 列出目标机实测记录。内部网格可能大于成片，不能将标定记录直接当成建议尺寸。

内部网格调整用 `render_adjustment: "h3_render_grid"` 表示。畸形 PNG 返回 `400 invalid_request`。节点或权重缺失时任务报告 `dwd_unavailable`。[Windows 实机记录](../windows/README.md#0270-h3-dwd-首尾帧与音轨验收)

### Ubuntu 普通视频

默认输出 768×448。配置 `omni.image_profiles` 后，纯图任务可在同画幅的宽高与图片容量内保留自定义尺寸。成片最长边至多 1280 px。超出当前图片数对应的范围时等比缩小，奇数边向下对齐为偶数，短边最低为 32 px。调整后返回实际宽高及告警。

### 渲染与素材

Windows 成片短边达到 720 时，内部宽高向上对齐 32，例如 1280×736 渲染、1280×720 交付。其余尺寸沿用向下对齐。回执给出 `requested_resolution`、`actual_resolution` 和 `render_resolution`。单图超建议值提示 `source_over_pixels`，高清输出遇小图提示 `source_below_hd`。Bridge 不为满足预算预先缩图，模型节点内部仍按工作流编码。

HTTP 请求体最大 48 MiB，Windows 普通视频解码后的 PNG 文件合计最多 36 MiB，每边最多 8192 px，单张解码面积最多 3200 万像素。文件传输、格式与解码边界独立于清晰度建议。

未启用实测档位的传统纯图路线保留工作副本缩放和总像素校验。音视频参考任务沿用原输入字节上限和最多 800 万像素校验。

## 在目标 Comfy 主机部署

1. 在目标主机检出固定的 ComfyBridge 提交，执行 `uv sync --project . --locked --extra mcp --no-editable`。完整检出提供 Qwen 的 SDK 配置和快照，以及全部 Python 模块。Omni 的 API 执行图作为包数据安装。
2. 在主机维护独立私有配置。可把 `COMFY_BRIDGE_CONFIG` 指向绝对路径，并在 `ubuntu/scripts/mcp-service.sh` 的所有调用沿用它。配置 `data_dir` 为固定的部署数据路径。命令和日志由现有管理脚本记录。
3. 按目标卡填写 `omni.gpu_pci`，并将 `omni.enabled` 设为 `true`。监听地址选择可信局域网的 IP。

```toml
[gateway]
max_pending_tasks = 8

[omni]
enabled = true
gpu_pci = "0000:03:00.0"
multiref_enabled = false
av_references_enabled = false
max_total_image_pixels = 48_000_000
```

混合参考默认关闭。目标机验收通过后，把 `omni.multiref_enabled` 设为 `true`。Windows 配置 `omni.image_resource_limits` 后采用上文的每帧像素上限。

未启用上述 Windows 实测路线时，`[omni.output_dimensions]` 保留已验收的宽高网格，包含 `min_width`、`max_width`、`width_step`、`min_height`、`max_height`、`height_step`，并覆盖默认尺寸。`omni.image_profiles` 登记实测通过的尺寸和图片总数，例如 `{ resolution = "768x768", max_images = 3 }`。档位的宽高须对齐 16 px，最长边至多 1280 px。启用档位后，纯图交付可在同画幅的已验收宽高和图片总数以内选自定义尺寸。旧网格也可作为宽高上限，重合档位使用显式容量。未配置 `image_profiles` 的实例沿用原网格和降档规则。

传统路线可通过 `omni.max_total_image_pixels` 收紧本机的 PNG 总像素预算。取值为 1 至 48,000,000 的整数，单位为像素。

同时开启 `omni.multiref_enabled` 与 `omni.av_references_enabled` 可接收音视频参考，后者默认关闭。含参考视频的新任务在受理前调用现有 ComfyUI Python 环境的 PyAV 检查，检查器不可用时返回 `503 backend_unavailable`。部署后通过原生 API 分别跑音频、视频和混合用例，核对 ComfyUI 接线与 MP4。

新提交使用被关闭的音视频参考、未启用的音视频尺寸或纯图请求无同画幅可用档位时，返回 `400 invalid_request`。关闭能力前已受理的等待任务，以及派发时发现所需节点或输入槽不可用的任务，记为 `failed/workflow_unavailable`。已有回执、在途任务状态和已完成的成片仍可查询。

构建后的离线验收运行 `.venv/bin/python scripts/check.py`。人员确认原 ComfyUI 就绪后，用 `ubuntu/scripts/mcp-service.sh` 管理 HTTP，用 `ubuntu/scripts/bridge-worker.sh` 管理 Qwen/H3 共享 worker。两者均支持 `start`、`status`、`stop`、`restart`。切换版本前排空队列。派发时只接受当前编译器版本，版本不匹配的排队任务以 `failed/workflow_version_unavailable` 结束。CLI 指定检出根目录为 `--root`。使用 `ubuntu/scripts/comfyui-service.sh status` 复核渲染就绪。[共享 worker 与切换](mcp.md#共享-worker-与切换)

Omni 依赖目标 ComfyUI 已装的对应节点与模型权重。对目标 AMD GPU，用只读传感器校验热点和风扇 PWM，并核对 ComfyUI 的任务级取消接口。取片使用现有 `ffprobe`，缺少时使用配置中 ComfyUI 环境自带的 PyAV。包的依赖、工作流和代码从同一检出生成。[任务温控](../ubuntu/README.md#任务温控)

H3 派发后由 ComfyUI 管理执行队列，由 Bridge Monitor 提供任务温控。执行子进程确认本任务运行后约每秒做一次独立资源采样，收尾时写入 `<data_dir>/omni-runs/<task_id>/resources.json`。`vram_before_bytes` 为提交前显存用量，`vram_peak_bytes` 为观测峰值，`vram_total_bytes` 为显存容量，`mem_available_min_bytes` 为系统可用内存低点，`vram_sample_count` 为有效显存采样数。峰值与计数包含提交前的有效基线，缺失的读数记为 `null`。[任务温控](../ubuntu/README.md#任务温控)

## 请求与恢复

提交使用 `Idempotency-Key`，为不超过 128 字符的字母、数字、点、下划线或短横线。以下 JSON 使用一张参考图生成视频。仅使用帧引导时，工作流填 `h3-omni-hybrid-v1`，输入包含 `prompt` 和至少一个帧字段 `first_frame` 或 `last_frame`，也可指定 `resolution`。

```json
{
  "workflow": "h3-omni-multiref-hybrid-v1",
  "input": {
    "prompt": "The cube in <Picture 1> moves across a white surface.",
    "resolution": "832x480",
    "reference_images": ["<PNG Base64>"]
  }
}
```

混合参考的首尾帧占引导槽。迁移原工作流时，如需继续用 `<Picture 1>` 引用首帧，将首帧放入 `reference_images` 的第一项。同一 PNG 用在多个槽时只上传一次。

### 模型发现与任务标识

`GET /api/v1/video/capabilities` 返回 `default_model`、`models` 和 `disabled_models`。每个启用模型公布输入模式到工作流 ID 的映射、步数、帧率、音轨和可用尺寸。仅启用 DWD 时 `default_model` 为 `null`，MCP 请求须显式指定模型。Omni 的兼容路径 `GET /api/v1/h3-omni/capabilities` 提供已配置的实测资源信息，无实测档位时返回 404。

原生请求仍直接指定 `workflow`。MCP 的 `video_submit` 接受 `model`，按输入模式映射到工作流。两种提交入口使用同一个任务库和幂等命名空间。MCP 的 `request_id` 等于原生 HTTP 的 `Idempotency-Key`，受理后使用 Bridge 返回的 `task_id` 查状态、取片。复用同一幂等键时切换模型或改素材返回 `request_conflict`。任务在受理时记录工作流及版本，续查、取片和派发恢复按该记录执行。[MCP 视频工具](mcp.md#视频工具)

MCP `video_capabilities` 与 HTTP 共用能力数据。读取 `default_resolutions` 和 `presets` 获取默认值和建议尺寸，`max_output_pixels` 是成片每帧上限，`recommended_image_pixels` 和 `advisory_seconds` 为建议值。Omni 的 `limits` 和 DWD 的 `profiles` 供估时参考。

MCP 的 `video_submit` 在路由前移除空参考数组。只提供引导帧时 Omni 走 `h3-omni-hybrid-v1`，DWD 走 `h3-dwd-fl2va-v1`。直接使用原生 HTTP 时请按指定工作流的输入表组装字段，DWD 仅传首尾引导素材，Omni 普通视频省略 `generate_audio`。

### 音视频参考

沿用混合参考工作流。在 `input` 中加入 `reference_videos`、`reference_audios` 中的一项或两项。两者均为 Base64 文件字符串数组，空数组等同省略。参考图和参考视频至少提供一种，首尾帧可选，输出使用默认 768×448。

| 字段 | 文件限制 | 提示词标签 |
| --- | --- | --- |
| `reference_images` | 最多一张 PNG，已有参考视频时可省略 | `<Picture 1>` |
| `reference_videos` | 最多一段无声 H.264 MP4，yuv420p，单一视频流。恒定 24 fps，48–90 帧，最大 384×224、4 MiB | `<Video 1>` |
| `reference_audios` | 最多一段 32 kHz、16 位 PCM WAV，单声道或双声道。2–4.2 秒，最大 1 MiB | `<Audio 1>` |

参考视频提供画面和动作条件，独立 WAV 提供声音条件。混合请求可同时引用 `<Picture 1>`、`<Video 1>` 和 `<Audio 1>`。省略一种素材时，提示词里也省略对应标签。ComfyUI 按模型帧格截齐参考视频。音视频参考任务的成片还要通过 32 kHz 立体声音轨解码检查。

```json
{
  "workflow": "h3-omni-multiref-hybrid-v1",
  "input": {
    "prompt": "Use <Picture 1> for the blue cube, <Video 1> for its hops, and <Audio 1> for the narration.",
    "first_frame": "<PNG Base64>",
    "last_frame": "<PNG Base64>",
    "reference_images": ["<PNG Base64>"],
    "reference_videos": ["<MP4 Base64>"],
    "reference_audios": ["<WAV Base64>"]
  }
}
```

### 本地片段重拍

`POST /api/v1/jobs` 使用工作流 `h3-omni-retake-v1`。在 `input` 提交以下字段，媒体均为不含 data URI 前缀的 Base64。

| 字段 | 约束 |
| --- | --- |
| `mode`、`prompt` | `recreate` 复刻原片，`transfer` 把原片动作迁移给目标主体。提示词可引用实际提供的 `<Picture 1>`、`<Video 1>` 和 `<Audio 1>`。 |
| `target_frames`、`resolution` | 整数 96–360，交付时长为帧数除以 24。宽高取已验收的 32 像素网格，省略时使用 768×448。 |
| `reference_images`、`first_frame`、`last_frame` | 参考图数组恰好一张 PNG。复刻模式同时提供首尾 PNG；迁移模式可以各自省略，只连接显式提供的目标帧。 |
| `reference_videos` | 恰好一段静音、单流 H.264 yuv420p MP4。24 fps，逐帧解码须恰好等于 `target_frames`；长边最多 384，短边最多 224，最大 12 MiB。 |
| `reference_audios` | 可选数组，最多一段 32 kHz PCM16 单声道或立体声 WAV，最大 2 MiB。每声道采样数与目标时长相符，允许一个采样的舍入差。 |

Bridge 将参考视频末帧复制到下一个 H3 帧格，在交付片尾放置尾帧引导，再将输出音画同时裁回目标时长。例如 15 秒交付 360 帧，模型内部使用 362 帧。结果检查完整视频帧数、尺寸、24 fps 和 32 kHz 立体声音轨时长。

`[omni]` 下的 `retake_profiles = []` 为默认配置。每项含 `resolution`、`min_frames`、`max_frames`，表示在此尺寸已经实机验收的连续帧数范围；单点验收使用相同的上下限。该工作流通过共享 worker 的原生队列派发，沿用下方的幂等、GPU 占用与温控语义。旧首尾帧和混合参考工作流继续使用各自已发布的输入契约。

2026-12-03，0.16.0 在 RX 7900 XTX 上为三个尺寸启用了 96–360 帧。下表列出实际生成并完整解码的样片，耗时包含调度和取片。显卡报告容量为 23.98 GiB，七条样片中观测到的最高显存占用为 23.78 GiB。

| 输出尺寸 | 4 秒动作迁移或复刻 | 15 秒复刻 |
| --- | --- | --- |
| 768×448 | 124.6 秒 | 431.1 秒 |
| 448×768 | 96.5 秒 | 433.1 秒 |
| 576×576 | 86.4 秒 | 375.1 秒 |

横屏另实测 129 帧，耗时 142.5 秒。Toonflow 正式画布生成了 120 帧的横屏片段，刷新后按原任务恢复。切换声音和回贴均由 NAS 的 FFmpeg 完成。

### 任务接口

单任务详情中的 `context.frames=124`、`context.fps=24` 描述交付的视频长度。运行中可能观察到采样、解码或封装阶段，`eta.task` 表示距 MP4 校验通过的预计剩余时间。`queue.scope` 说明位置来自 Bridge 派发队列还是 ComfyUI。取片依据顶层 `completed`。[任务状态契约](task-status.md)

在 0.17.0 正式机的首尾帧任务上，查询曾返回第 6/8 采样步及该阶段剩余 15–17 秒。随后经历解码、收集，最终 MP4 的字节数与 SHA-256 均和接口回执一致。[正式机验收](mcp-rollout.md)

| 接口 | 响应 |
| --- | --- |
| `POST /api/v1/jobs` | 持久接单后返回 HTTP 202 和 `task_id`、`state`。幂等键和规范化输入都相同时返回原任务。改变工作流、素材顺序或尺寸意图时请使用新幂等键，冲突返回 409。等待和运行任务达到配置上限时返回 429。 |
| `GET /api/v1/jobs` | 返回 `items` 和 `next_cursor`。支持 `limit`、`cursor`，或按精确的 `request_key` 找回丢失受理响应的任务。 |
| `GET /api/v1/jobs/{id}` | 返回已持久化状态和 `status_detail`。状态包括 `queued`、`dispatching`、`submitted`、`running`、`collecting`、`completed`、`failed`、`cancelled`、`unknown`。 |
| `POST /api/v1/jobs/{id}/cancel` | 取消等待派发的任务，保留任务记录。已进入派发返回 409。 |
| `GET /api/v1/jobs/{id}/result` | 取回 MP4 文件流。响应带 `X-Content-SHA256`，任务回执的 `result` 带字节数和哈希。`video_result` 查文件类型和大小，服务端在实际下载时复核 SHA-256，文件缺失或内容损坏时返回 `409 result_unavailable`。 |

Bridge 按同一任务 ID 恢复。调用方断连后查询原 ID 或原幂等键。ComfyUI 明确拒绝校验时任务为 `failed/prompt_rejected`。提交状态不确定时观察原 prompt 的队列或历史，客户端可按原任务继续查。媒体转存和分镜归属由调用方处理。

确认外部 GPU 活动后，新请求返回 `503 external_gpu_busy`。仍在 Bridge 等待派发的任务保存为 `failed/external_gpu_busy`。已交给 ComfyUI 的任务继续执行，单任务查询在占用证据有效时附带 `environment_error` 的 `code` 和 `observed_at`。后端尚未就绪时可在 Bridge 队列等待，启用按需启动的部署使用 `wait_timeout` 作为环境等待上限。

温控降温等待期间，新任务保持 `queued`，并可见 `thermal_cooldown`。确认温控中断的任务为 `failed/thermal_stop`。取消结果不确定时沿用原 ID 续查，在中断前已成功的成片仍可取回。
