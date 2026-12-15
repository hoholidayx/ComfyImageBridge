# 配置与部署边界

## Windows

正式服务读取独立 `config/windows.toml`。安装、启动和后端路径见 [Windows 部署](../windows/README.md)。模型映射见[默认值与回退](#uni-默认模型与回退)。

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
| `environment_monitor.auto_start` | 默认 `false`。启用后，受理的任务最长按 `wait_timeout` 等待环境就绪。确认停机、睡眠门禁开放、端口和目标 GPU 空闲、温控已放行后，沿用原启动脚本并执行就绪烟测。启动前复查两份持久队列。手动停机后，由停机完成后新受理且仍在等待的任务触发启动。 |
| `environment_monitor.gpu_pci` | 目标 AMD GPU 的完整 PCI 地址。H3 Omni 启用时沿用 `omni.gpu_pci`。独立生图部署可指定此项，缺省时使用配置中的 `omni.gpu_pci` 或唯一识别到的 AMD GPU。 |
| `mcp.host` / `mcp.port` | 随包配置为 `lan:8787`，启动时选择已连接物理网卡上唯一的 RFC 1918 地址。也可显式指定私网或回环 IPv4。旧配置缺少 `host` 时沿用回环地址。[MCP 部署](mcp.md) |
| `image_jobs.max_pending_tasks` | 8，MCP 与 OpenAI Images 共用队列允许的最大活跃任务数，取正整数。升级时可把原 `mcp.max_pending_tasks` 的值移到此处。加载时优先使用新键，其次读取原键。 |
| `tts.enabled` | `false`。开启后同一 MCP 提供 Breeze 2 Q8 CPU 语音工具，不新增监听，不让语音触发 GPU 后端启动。[CPU TTS 配置与验收](tts.md) |
| `openai_images.enabled` | `false`。设为 `true` 后，同一 Bridge 监听提供可信内网免密的模型列表和生图接口。 |
| `openai_images.wait_timeout_seconds` | 120 秒，取 1–1200 的整数。控制 OpenAI Images 在受理任务后同步等待的时长。[OpenAI Images 接入](openai-images.md) |
| `h3_image.enabled` | `false`。启用后，两个 MCP 传输及已启用的 OpenAI Images 公开 `minimax-h3-image`。原有配置可直接升级，默认模型是 Qwen。 |
| `h3_image.max_images` | 2，允许配置 1–16。按目标机的节点能力和实测显存设置。 |
| `h3_image.max_reference_pixels` | 4194304，每张参考图的视觉、VAE 两条编码路径各自允许的最大像素数。 |
| `h3_image.max_total_pixels` | 12582912，预算为输出画布面积加每张参考图两条编码路径的面积之和，重复参考逐张计入。[计算方法与示例](openai-images.md#h3-image-参考图预算) |
| `omni.av_references_enabled` | `false`。与 `omni.multiref_enabled` 同时开启后，H3 混合入口可接收独立 WAV 和无声 MP4，输出固定为 768×448。MP4 参考由 ComfyUI 环境已有的 PyAV 检查。[H3 音视频参考](native-jobs.md#音视频参考) |
| `omni.max_total_image_pixels` | `48000000`，取 1 至 48000000 的整数。限制 H3 新任务首尾帧和参考图的像素总和。带音视频时有效上限取此值与 `8000000` 中的较小值。[H3 原生任务接口](native-jobs.md) |

原生工作流与调用方凭据配置见[任务接口部署](native-jobs.md)。

配置文件本身不含密钥。实际主机的配置应单独备份，升级时人工合并新增键，避免覆盖。`COMFY_WORKFLOW_HOME` 可指定模块根目录；脚本与 SDK 必须指向同一根目录，以免使用不同数据和状态文件。

ComfyUI 的 uv 环境与本模块 `.venv` 相互独立。管理脚本会检查原启动脚本及受保护环境；原脚本需要改变依赖时应停止并诊断，不能改用裸 `python main.py` 绕过。启动参数、HSA/MIOpen 设置继续属于原脚本。

从 0.8.x 升级时，按新版文件清单更新部署目录。移除旧版的 `config/client-contract.json` 及 Python 包中的 `workflow_bridge.py`、`runtime_bridge.py`、`runtime_operation_worker.py`，保留实际配置和运行数据。外部调用方使用 [MCP 接口](mcp.md)。

## UNI 默认模型与回退

`model` 决定加载哪套权重。`preset` 只控制所选模型的采样方式。文生图和编辑的 SDK / CLI 入口仍为 `qwen-image-2.1-t2i` 和 `qwen-image-2.1-edit`，调用 `comfy-workflow list-workflows` 可查看 `default_model` 和 `qwen_models` 中各档的步数、CFG 和 LoRA 开关。在请求 JSON 中传 `model`。例如 `{"model":"chatr-omni-90k","preset":"quality","prompt":"A blue cube"}`。

| 模型 ID | SDK / MCP 档位 | OpenAI Images 的 quality | 加速 LoRA | 步数 | CFG |
| --- | --- | --- | --- | --- | --- |
| `chatr-omni-90k` | `fast` 或省略 | `low`、`auto` 或省略 | Turbo 1.0 | 8 | 1 |
| `chatr-omni-90k` | `quality` | `medium`、`high` | 关闭 | 35 | 5 |
| `qwen-image-2.1` | `fast` | `low` | Pruna | 6 | 1 |
| `qwen-image-2.1` | `quality` 或省略 | `medium`、`high`、`auto` 或省略 | 关闭 | 40 | 1 |

四种组合都使用原生 KSampler、Euler/simple、denoise 1。ChatR 两档都经过 ModelSamplingFlux 和 KV cache。35 步直接使用融合了 Omni 的 90K 权重，跳过额外的 Turbo LoRA，保留编码器的负向条件连接。负向提示词固定为空。此配置跟随 ChatR 发布的 [35 步文生图和编辑示例](https://huggingface.co/chatrlabs/Qwen-Image-2.1-Uncensored-Omni-Quantized/tree/main/ComfyUI_workflows)。[模型卡的通用推荐](https://huggingface.co/chatrlabs/Qwen-Image-2.1-Uncensored-Omni-Quantized#recommended-settings) 同样使用 35 步、CFG 5，但推荐 `er_sde/simple` 和一个空格的负向提示词。Bridge 沿用现有 INT8 ConvRot 权重。35 步组合仅做过离线验证，尚无目标机出图结论。

编辑接受 1–10 张有序 PNG，auto 使用编码器的 latent。文生图保留 seed，编辑每次新任务独立抽取。SDK 兼容与当前模型匹配的固定 `steps` 或 `use_lora`，冲突参数直接拒绝。MCP 和 OpenAI Images 不开放底层参数。H3 Image 仍默认 quality，两档均为 6 步。

ChatR 使用 `qwen-image-2.1-step90000-INT8-ConvRot-comfy.safetensors`、`chatrlabs-omni-turbo-8step-fp32.safetensors`，与原版共用 `qwen3vl_8b_int8_convrot.safetensors` 和 `qwen_image_2.1_vae_bf16.safetensors`。两档共用 `workflows/chatr/` 下的 `ChatR-Omni-90K-8step-test.json`。文件名来自 UI 导出，步数由编译器按档位注入。原版快照在 `workflows/`。两套快照分别校验清单、SHA-256 和拓扑。显式同步只更新默认模型，发布前校验两个分支。校验失败不会自动换模型。

### 升级和回退

- 新安装省略 `model` 时选择 `chatr-omni-90k`。在 `[qwen_image]` 使用 `default_model = "qwen-image-2.1"` 可切回原版，恢复用 `"chatr-omni-90k"`。旧配置 `default_preset = "chatr"` 和 `"quality"` 分别对应 ChatR 和原版。新旧键只保留一个。显式传入模型时不受此设置影响。
- 原先用 `preset="chatr"` 的客户端改用 `model="chatr-omni-90k"` 和 `preset="fast"`。旧客户端如果固定发送 `model="qwen-image-2.1"` 且不传档位，升级后将使用原版 40 步。想继续用原版 6 步或 40 步的客户端须显式传原版模型名。
- 切换版本前排空队列，备份配置和应用目录。重启 Bridge 并刷新客户端工具列表，无需重启 ComfyUI。新任务保存受理时的模型和档位，旧待派发记录按原规则解释。原 ID 优先续查或取图，旧 ChatR 重放可省略档位。验证新映射使用新 ID。回滚旧程序前先排空并取回新结果，恢复旧配置和配套客户端，旧程序无法识别新增的模型选择。
