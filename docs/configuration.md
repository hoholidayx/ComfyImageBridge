# 配置与部署边界

## Windows

正式服务读取独立 `config/windows.toml`。安装、启动和后端路径见 [Windows 部署](../windows/README.md)。模型映射见[模型和档位](#uni-模型和档位)。

使用[七天保留策略](media-retention.md)的 Windows 实例由系统任务回收结果。关闭内置维护后图片队列仍会按数量淘汰，部署时须同步调整 `retention.max_tasks`。下表的 100 条为未接入该策略时的默认值。

Windows 的 [H3 Image 九图配置](../windows/h3-image.toml)单独启用 `minimax-h3-image`，允许最多 9 张参考图，单条编码路径上限 4,194,304，画布与全部编码合计上限 21,692,416 像素。通用配置仍默认关闭，未设置上限时沿用下表的双图预算。按[部署说明](../windows/README.md#minimax-h3-image-九图配置)合并并验收，保留原 `qwen_image` 设置。

## Ubuntu

Linux 部署保留完整仓库目录结构，包括配置、脚本、工作流和示例；推荐部署为 `~/workspace/comfy-workflow-api`。本项目当前面向源码 checkout + `uv sync --locked` 的运行方式；不要只复制 wheel 后丢弃配套文件。

主要配置在 `config/settings.toml`：

| 配置 | 默认值 / 要求 |
| --- | --- |
| `base_url` | `http://127.0.0.1:8188`；与现有 ComfyUI 地址一致 |
| `data_dir` | 相对包根目录的 `data` |
| `service.comfy_dir` | `~/workspace/ComfyUI`；在 Ubuntu 用户环境中展开 |
| `service.run_script` | 相对 ComfyUI 根目录的 `run_comfyui.sh`，也可用绝对路径 |
| `service.uv_bin` | 空值时按环境变量、PATH 与用户 uv 路径查找 |
| `retention.auto_cleanup` | 默认开启，Bridge 服务启动时执行一次维护，此后每 5 分钟执行一次 |
| `retention.log_max_bytes` / `log_backups` | 单份 8 MiB，每个日志保留 3 份归档 |
| `retention.max_tasks` | 100；清理模块管理的旧任务及其专用产物 |
| `retention.comfy_input_dir` / `comfy_output_dir` | 默认从 ComfyUI 根目录推导 `input/comfy-workflow-api`、`output/comfy-workflow-api` |
| `sleep_guard` | 默认自动检测主机定时休眠，空闲宽限期 10 秒。设为 `false` 可跳过检测和自动持锁。[策略判定](../ubuntu/README.md#按主机策略防睡眠) |
| `environment_monitor.auto_start` | Windows 默认 `true`，生成请求会通过原启动脚本或配置的参数拉起离线的 ComfyUI。Ubuntu 默认 `false`。Ubuntu 启用后，受理的任务最长按 `wait_timeout` 等待环境就绪。确认停机、睡眠门禁开放、端口和目标 GPU 空闲、温控已放行后，沿用原启动脚本并执行就绪烟测。启动前复查两份持久队列。手动停机后，由停机完成后新受理且仍在等待的任务触发启动。 |
| `environment_monitor.gpu_pci` | 目标 AMD GPU 的完整 PCI 地址。H3 Omni 启用时沿用 `omni.gpu_pci`。独立生图部署可指定此项，缺省时使用配置中的 `omni.gpu_pci` 或唯一识别到的 AMD GPU。 |
| `mcp.host` / `mcp.port` | 随包配置为 `lan:8787`，启动时选择已连接物理网卡上唯一的 RFC 1918 地址。也可显式指定私网或回环 IPv4。[MCP 部署](mcp.md) |
| `image_jobs.max_pending_tasks` | 8，MCP 图片队列允许的最大活跃任务数，取正整数。 |
| `tts.enabled` | 默认 `false`。仅 Ubuntu 可开启同一 MCP 下的 Breeze 2 Q8 CPU 语音工具。Windows 设为 `true` 会导致 Bridge 启动失败。此项不控制 Mac Studio。[CPU TTS 配置与验收](tts.md) |
| `h3_image.enabled` | `false`。启用后，HTTP MCP 与 stdio 公开 `minimax-h3-image`。 |
| `h3_image.max_images` | 2，允许配置 1–16。按目标机的节点能力和实测显存设置。 |
| `h3_image.max_reference_pixels` | 4194304，每张参考图的视觉、VAE 两条编码路径各自允许的最大像素数。 |
| `h3_image.max_total_pixels` | 12582912，预算为输出画布面积加每张参考图两条编码路径的面积之和，重复参考逐张计入。[计算方法与示例](mcp.md#h3-image-参考图预算) |
| `omni.av_references_enabled` | `false`。与 `omni.multiref_enabled` 同时开启后，H3 混合入口可接收独立 WAV 和无声 MP4，输出固定为 768×448。MP4 参考由 ComfyUI 环境已有的 PyAV 检查。[H3 音视频参考](native-jobs.md#音视频参考) |
| `omni.image_resource_limits` | Windows 普通视频的[耗时标定记录](../windows/README.md#h3-omni-普通视频)。Windows 普通视频默认按画幅生成约 480p 样片。Omni 和 DWD 都可自定义宽高，成片每帧最多 921,600 像素，例如 720×1280、960×960 或 1536×600。预设只作建议。 |
| `omni.max_total_image_pixels` | `48000000`，取 1 至 48000000 的整数。仅限制未配置实测档位的传统路线和音视频参考任务。Windows 实测路线的纯图输入不受此总数限制。带音视频时有效上限取此值与 `8000000` 中的较小值。[H3 原生任务接口](native-jobs.md) |

原生工作流配置见[任务接口部署](native-jobs.md)。局域网客户端只需服务地址。旧 `[gateway.client_tokens]` 不再生效，新安装无需创建密钥文件。

配置文件本身不含密钥。实际主机的配置应单独备份，升级时人工合并新增键，避免覆盖。`COMFY_WORKFLOW_HOME` 可指定模块根目录；脚本与 SDK 必须指向同一根目录，以免使用不同数据和状态文件。

ComfyUI 的 uv 环境与本模块 `.venv` 相互独立。管理脚本会检查原启动脚本及受保护环境；原脚本需要改变依赖时应停止并诊断，不能改用裸 `python main.py` 绕过。启动参数、HSA/MIOpen 设置继续属于原脚本。

## UNI 模型和档位

`model` 决定加载哪套权重。`preset` 只控制所选模型的采样方式。文生图和编辑的 SDK / CLI 入口仍为 `qwen-image-2.1-t2i` 和 `qwen-image-2.1-edit`，调用 `comfy-workflow list-workflows` 可查看 `default_model` 和 `qwen_models` 中各档的步数、CFG 和 LoRA 开关。在请求 JSON 中传 `model`。例如 `{"model":"chatr-omni","preset":"quality","prompt":"A blue cube"}`。

| 模型 ID | SDK / MCP 档位 | 加速 LoRA | 步数 | CFG |
| --- | --- | --- | --- | --- |
| `chatr-omni` | `fast` 或省略 | Turbo 1.0 | 8 | 1 |
| `chatr-omni` | `quality` | 关闭 | 35 | 5 |
| `qwen-image-2.1` | `fast` | Pruna | 6 | 1 |
| `qwen-image-2.1` | `quality` 或省略 | 关闭 | 40 | 1 |

四种组合均使用原生 KSampler、simple、denoise 1，负向提示词固定为空。编辑接受 1–10 张有序 PNG。文生图保留 seed，编辑每次新任务独立抽取。SDK、CLI 和 MCP 均不接受自定义步数、CFG、加速 LoRA 开关或负向提示词。H3 Image 单独选择，建议省略档位。请求层默认 `quality`，与 `fast` 共用原生 6 步。

### ChatR 后端切换

```toml
[qwen_image]
default_model = "chatr-omni"
chatr_backend = "90k"
```

在现有配置段内修改 `chatr_backend`，保留平台参数。排空队列后仅重启 Bridge。两套快照可同时安装，服务每次只选一套处理新的 ChatR 请求。MCP 与 Pi 始终使用 `chatr-omni`，请求不能指定后端。已受理任务固定后端，按原 ID 重试仍取原任务。要在切换后重跑请使用新 ID。

| 后端 | 主权重 | fast LoRA | 采样器 | 快照目录 |
| --- | --- | --- | --- | --- |
| `90k`（默认） | `qwen-image-2.1-step90000-INT8-ConvRot-comfy.safetensors` | `chatrlabs-omni-turbo-8step-fp32.safetensors` | Euler | `workflows/chatr-omni-90k/` |
| `v0.2` | `qwen-image-2.1-omni-v0.2-INT8-ConvRot-comfy.safetensors` | `chatrlabs-omni-turbo-v0.2-8step-fp32.safetensors` | er_sde | `workflows/chatr/` |

两套均经过 ModelSamplingFlux（max_shift 0.6935483870967742，base_shift 0.5）。90K 通过子图开关选择 Turbo 或直连主模型，编辑 auto 使用编码器 latent。v0.2 采用[官方固定版本 d0d74a2](https://huggingface.co/chatrlabs/Qwen-Image-2.1-Uncensored-Omni-Quantized/tree/d0d74a2/omni_v0.2/ComfyUI_workflows)的图结构。fast 文生图使用 `LoraLoaderBypassModelOnly`，编辑使用 `LoraLoaderModelOnly`。quality 旁路 Turbo LoRA。v0.2 编辑 auto 按首图宽高比（截到 1:4 至 4:1）计算约 1 MP、32 对齐的画布。4 步仅用于独立 UI 测试。

原版 UNI 使用 Euler，auto 使用编码器 latent，快照在 `workflows/`。三套复用 `qwen3vl_8b_int8_convrot.safetensors` 和 `qwen_image_2.1_vae_bf16.safetensors`。显式同步只更新部署默认模型所选快照，发布前分别校验三份清单、SHA-256 和拓扑。校验失败不会自动换模型。

省略 `model` 时使用 `[qwen_image]` 中的 `default_model`，默认值为 `"chatr-omni"`。如需默认使用原版，设置 `default_model = "qwen-image-2.1"`。排空队列后重启 Bridge 并重新连接 MCP。无需重启 ComfyUI。

原版 `qwen-image-2.1` 省略 `preset` 时默认走 `quality`。在现有 `[qwen_image]` 段设置 `uni_default_preset = "fast"`，可让原版文生图和编辑默认走 6 步 Pruna LoRA。显式传 `preset` 优先。排空队列后重启 Bridge。MCP 的档位说明和 `comfy-workflow list-workflows` 会显示当前默认值。重放切换前的任务时，显式传原档位并沿用任务 ID。

### PoseStudio 双参考编辑

调用方需要用已知的姿态深度图控制姿态时，在 SDK `qwen-image-2.1-edit` 的请求对象或 CLI `--request` JSON 中显式传 `"pose_control": true`。这个值表示请求启用 PoseStudio。Bridge 不识别图片是不是深度图，也不会根据图片张数开启开关。

当前仅在 `v0.2` 的 `chatr-omni` 恰好收到两张参考图时启用，`fast` 和 `quality` 均可。在 `images` 中提供深度图和人物参考图的 PNG 路径，深度图可放第 1 或第 2 张。换序时更新提示词的图片编号。使用自动画布时，首图宽高比可能影响输出尺寸。普通 UNI 编辑可传 1–10 张参考图，省略开关或传 `false`。其他 ChatR 和原版 UNI 请求会忽略 `true`。H3 Image 收到 `true` 会在入队或上传前拒绝，返回 `invalid_request`。

启用时，`LoraLoaderModelOnly` 用强度 `1.0` 加载 `VNCCS_QI2_PoseStudioV3.safetensors`，接在 fast 的 Turbo LoRA 或 quality 的主模型之后，再进入 `QwenImage21Cache`。Bridge 在提交前核对 ComfyUI 的 LoRA 选项，缺少文件或加载节点时抛出带 `pose_control_unavailable` 错误码的 SDK 异常。临时连接故障在直连 SDK 和 CLI 中按后端不可用报告。MCP 的队列任务会按原 ID 在派发等待时限内重试。[MCP 参数示例](mcp.md#用姿态参考深度图编辑)


## H3 Motion Context

Windows 可选的[连续镜头](h3-motion-context.md)，默认关闭。依赖 `omni.enabled = true`、`[[omni.image_resource_limits]]`、Motion Context v1.2.0 和可执行的 FFmpeg、ffprobe。下列两个绝对目录必须与本机 ComfyUI 和维护脚本使用的根目录一致。

```toml
[omni.motion]
enabled = false
output_dir = "E:/ComfyUI/output"
models_dir = "E:/ComfyUI/models"
idle_seconds = 604800
```

`idle_seconds` 为正整数，按新链创建时的配置生效。ffprobe 优先取 `video.ffprobe_path`，再取 `omni.ffprobe_path` 或 PATH。FFmpeg 默认与其同目录，也可填 `omni.motion.ffmpeg_path`。开关只影响可选续写入口，普通 Omni 及 DWD 配置不变。

## H3 普通视频帧数

可传 `duration`（秒，大于 0 且最多 10）或 `frames`（整数 1–240），二选一。两项都省略时默认 124 帧。按 24 fps 向上对齐到 5 + 17k 帧，原长交付，不裁剪。5 秒交付 124 帧，10 秒交付 243 帧（10.125 秒）。Omni 的 `[[omni.image_resource_limits]]` 和 0.32.0 起 DWD 的 `[[h3_dwd.resource_limits]]` 均可按标定样片填写实际 `frames`，省略为 124。各档的渲染、素材、编码像素和时间来自同一组合。

## H3 DWD 部署配置

Windows 使用 `[h3_dwd].enabled` 单独启用 H3 FL2VA 1.5 两步视频。0.32.0 新增标定时，两个模型的 `resolution` 填实际内部网格，旧记录按原向下对齐的面积计算。每条 `[[h3_dwd.resource_limits]]` 填内部尺寸、实际交付帧数 `frames`（默认 124）和耗时 `seconds`。DWD 按渲染像素乘帧数估时，Omni 还参考素材与编码像素。Bridge 保留原图、槽位和顺序。单张超过 921,600 像素、预计超过 600 秒或缺少耗时实测时只提示，继续受理。DWD 生成音轨默认开启，可用 `generate_audio: false` 关闭。

Windows 视频验证可共用 `[video].ffprobe_path`，省略时沿用已有 `[omni].ffprobe_path`。Ubuntu 的正式配置保持 DWD 禁用。[节点安装与 Windows 验收](../windows/README.md#h3-dwd-两步帧引导视频)
