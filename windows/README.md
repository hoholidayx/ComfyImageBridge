# Windows 原生最小接入

正式主机另装[媒体维护任务](../docs/media-retention.md)，每 15 分钟按任务记录清理副本、过期结果和轮转日志。安装包或示例配置本身不会注册任务。升级时保留主机的独立配置与维护脚本。

Bridge 用自己的 CPython 3.12 环境连接本机 ComfyUI，复用现有后端，离线时默认由生成请求触发启动。不需要 WSL、管理员、Torch 或第二套模型。新装默认监听 Windows 的局域网 IPv4 的 8787 端口，ComfyUI 后端仍是 `127.0.0.1:8188`。不修改 ComfyUI、GPU 驱动、防火墙、开机自启或 Pi/Orca 客户端。

## 目录与分工

- 把项目检出/发布到 `E:\ComfyBridge\app`（须含 `src`、`workflows`、`pyproject.toml`、`uv.lock` 和 `windows/`）。
- `config\windows.toml` 是本机配置；`data\` 保存队列、回执和用于取件的结果。服务日志在 `logs\bridge.log`。图片、视频烟测的导出目录可单独指定为 `E:\tmp\comfybridge-smoke`。
- Linux 与 Windows 都调用同一个 Python 包的 `shared.queues`、工作流编译器、版本化快照、SQLite 任务队列、HTTP/MCP 协议和结果验证。从仓库根运行 `git archive --format=zip -o bridge.zip HEAD src workflows examples tests/support pyproject.toml uv.lock windows`，解压到 app。Windows 发布包不含 Linux 部署目录。
- Linux 运维脚本独立保留。Windows 不提供故障自动重启、热保护、硬件统计、休眠恢复、Breeze CPU TTS、原生 stdio、Omni 音视频参考或 retake。Windows 仍受系统和驱动本身的硬件保护。结果不会因请求中途失联而自动重新提交。

## 0.34.1 图片工具说明

图片 MCP 只列选模、提交与取图所需信息。用 `tools/list` 核对模型枚举、H3 图片上限和姿态开关。采样配置仍保留在结果中。由 0.34.0 升级时配置与工作流不变，队列空闲后仅重启 Bridge。

## MiniMax H3 Image 九图配置

0.34.0 已在 Windows 实测文生图和 1、2、4、8、9 图编辑。新装时按需启用。核对[三份现有权重和节点](../docs/h3-image-integration.md#3-权重与执行图)后，将 [h3-image.toml](h3-image.toml) 中的 `[h3_image]` 合入私有配置。已有同名节时替换该节，保留 `[qwen_image]` 及其 ChatR 版本。移除已停用的实验转发键 `route_chatr` 和 `pony_temp.route_chatr_t2i`。回滚时一起恢复原正式包及匹配的私有配置，保留任务库和结果。

该配置允许 0–9 张有序 PNG，每张单路编码上限 4,194,304，所有视觉、VAE 编码和输出画布合计上限 21,692,416 像素。先核对 `tools/list`。仅在获准实机验收后，使用下方烟测命令的 `--model minimax-h3-image`，默认 1024×1024。省略 `--edit` 跑文生图，编辑时按顺序在 `--edit` 后列出 PNG 路径。用 `--size 1376x2048` 验证九张 256×256 小方图的预算边界。脚本核对实际模型、采样、种子、PNG 尺寸和摘要。见[实机矩阵](../docs/h3-image-integration.md#7-开发验收与回滚)中的显存、耗时、参考图顺序和混排记录。

## 后端目录与迁移

保持现有自启策略。后端监听 `127.0.0.1:8188`，已有的 LAN 转发单独保留。确认两套 Bridge 队列及 ComfyUI 队列均为空，停止 Bridge，核对回环监听 PID、创建时间和命令再停后端。备份原任务 XML、启动脚本、YAML 和 TOML。同盘改名为 `E:\ComfyUI`，不移动其他盘内容或重装模型。

- 将原脚本改名为 `Start-ComfyUI.cmd`，ROOT 指向 `E:\ComfyUI`。使用 `runtime\python-rocm102\python.exe`、`--vram-headroom 1` 和 `--output-directory "%ROOT%\output"`。保留 MIOPEN_FIND_MODE=2 并清除全局 COMFYUI_ENABLE_MIOPEN。
- `runtime\ComfyUI_windows_portable\ComfyUI\extra_model_paths.yaml` 使用 `base_path: E:/ComfyUI/models`。Bridge 的 service 三个路径见 settings.example.toml，不同时配置 windows_args。auto_start 默认开启。
- 原任务迁为 `ComfyUI-Local`，沿用主体、触发条件和设置，只保留一个可用入口。工作目录为 `E:\ComfyUI`，cmd.exe 参数为 `/d /c E:\ComfyUI\Start-ComfyUI.cmd 1>E:\ComfyUI\stage\comfy-task.log 2>&1`。用 Start-ScheduledTask 启动，核对回环进程路径、/system_stats 中 0.48.0、2.15.0+rocm10.2.0 和实际 argv，再启动 Bridge。
- 目录回滚需再次排空并停机，停用新任务，反向改名并恢复四份备份。单独回滚 Bridge 只换 app，保留现配置与数据。

## 安装、验证与启停

独立 Python 3.12 与 uv 的绝对路径按本机填写。安装脚本只写专用 Bridge 目录，使用同一份 `uv.lock`；不替换现有配置或 Comfy 的解释器。不要把共享目录/磁盘根传给安装脚本。脚本会限制该专用目录权限为本用户、SYSTEM 与本机 Administrators。

```powershell
cd E:\ComfyBridge\app\windows
.\install.ps1 -Python 'C:\Path\to\Python312\python.exe' -Uv 'E:\ComfyBridge\tools\uv.exe'
# 核对 config\windows.toml 中 ComfyUI 实际路径、ffprobe.exe 和后端回环地址
.\bridge.ps1 start
.\bridge.ps1 status
Invoke-RestMethod 'http://<Windows-LAN-IP>:8787/healthz'
E:\ComfyBridge\.venv\Scripts\python.exe -B -m unittest discover -s . -p "test_*.py" -v
```

`restart` 和 `stop` 只针对这份 Bridge，启动命令退出或 SSH 断线后服务继续运行；没有注册系统服务，机器重启后需重新 `start`。`stop` 不会向任意 PID 或 GPU 生成任务发终止信号。建议无活动任务时重启；数据库及已完成结果保留。

安装脚本按 Windows 默认路由选择局域网 IPv4 并写入首次生成的 `windows.toml`。也可以传 `-ListenHost <IPv4>` 指定网卡地址，或传 `-ListenHost 127.0.0.1` 主动改为仅本机。重复安装不会覆盖现有配置。已有安装或 DHCP 地址变更后，改对应配置的 `[mcp].host` 并重启 Bridge。直接复制样例而不走安装脚本时，也要把 `lan` 换成目标 IPv4。

### 按需启动 ComfyUI

在本机 `config\windows.toml` 中省略 `[environment_monitor].auto_start` 即默认开启。如需仅复用现有实例，显式设置 `auto_start = false`。`[service]` 填绝对 `comfy_dir` 与已验证的 `run_script`（`.cmd`、`.bat` 或 `.ps1`），让原脚本继续管理 vram headroom 等参数。解释器不在 ComfyUI 便携目录旁时，另填绝对 `windows_python`，应与实际监听进程的可执行文件一致。使用 CPython venv 启动脚本时，可在该环境运行 `python -c "import sys; print(sys._base_executable)"` 核对基础解释器路径，脚本仍使用原 venv。若不使用脚本，可改填 `windows_args`，含 `main.py` 与原有参数，端口必须匹配 `base_url`。两种启动方式二选一。可配置 `startup_timeout_seconds`，默认 180 秒。

已有健康实例会直接复用；没有实例时并发生成请求共享一次启动，等监听进程身份、`/system_stats` 和 `/prompt` 校验通过后才把任务提交给 ComfyUI。占用端口且归属不符、启动失败或超时会报错，不杀进程或自动重启。日志在 `data\windows-comfyui\startup.log`。关闭该选项并重启 Bridge 即恢复只复用模式，不会终止已启动的 ComfyUI。

`startup.json` 与日志同目录，记录启动命令、工作目录、启动器和监听进程的 PID 与创建时间。启动失败时，同一命令的重试间隔从该次启动算起，取 `wait_timeout` 和 `startup_timeout_seconds` 中的较大值。期间探测到健康实例即可继续派发，下次掉线可重新启动。端口或权限被拒时，具体原因见 `logs\bridge.log`。Bridge 沿用当前 ComfyUI 启动脚本中的 GPU 设置。

### 空闲释放显存

Windows Bridge 的派发线程默认每 15 秒检查一次。启用按需启动时，连续空闲 1 小时后只结束由本数据目录启动且能验证归属的 ComfyUI 监听进程，释放它的内存与显存。Bridge、Windows、其他 GPU 工作负载与系统转发保持原状。下次通过 Bridge 生成会按原配置冷启动。直接访问 8188 不会触发启动。

- 在 `[service]` 设置 `idle_stop_seconds = 3600`，省略时同值，填 `0` 只关闭空闲停止。设置 `auto_start = false` 同时关闭按需启动和空闲停止。配置变更在重启 Bridge 后生效，空闲时间重新计算。
- 受理、提交、取件和未完成的图片或视频任务保护后端。检查 ComfyUI 的 `/prompt` 和最近一项历史 ID，运行、排队或历史变化会重置计时。健康查询不续期。探测失败或任务库不可用时放弃本轮，重新确认空闲。
- 到期时在启动互斥锁内复核启动记录、命令、解释器、PID 与创建时间。脚本方式还要求能从运行中的 main.py 回溯至原启动器。手动启动、启动器已退出无法追溯或换过监听进程的实例只复用。临停前锁定两库写入，复查 `/queue` 两个列表和端口，按进程句柄结束监听者，不结束进程树。
- 确认监听释放后，`data\windows-comfyui\startup.json` 写入 `phase=idle_stopped` 和 `idle_stopped_at`。另查 `logs\bridge.log`。直接向 ComfyUI 提交的请求不受 Bridge 锁保护，最后一次查队列和结束进程之间存在短暂竞态。需要持续使用 Web UI 或绕过 Bridge 并发提交时，设置 `idle_stop_seconds = 0`。

| 调用方 | 接口 |
| --- | --- |
| 图片工具 | MCP `/mcp`：`image_generate` 或 `image_submit` → `image_status` → `image_result`；通过 `images` 提交参考图。 |
| H3 视频 | 原生 HTTP 用 `Idempotency-Key` 提交 `POST /api/v1/jobs`。HTTP MCP 使用 `video_capabilities` 查询能力，`video_submit` 提交，凭返回的 `task_id` 调用 `video_status` 和 `video_result`。完成后按 `download_path` 直接下载 MP4。[原生 API](../docs/native-jobs.md) · [视频 Skill](../skills/comfy-video-mcp/SKILL.md) |
| Mac / LAN | 直接访问 `http://<Windows-LAN-IP>:8787/mcp`，用启动脚本打印的地址。Bridge 不改 Windows 防火墙；若系统防火墙拦截，检查可信局域网网络配置。 |

可信局域网内只需 Bridge 地址。安装不再创建视频令牌。新版本忽略旧的 `[gateway.client_tokens]` 配置，回滚前请保留原配置和密钥文件。所有能访问 Bridge 的客户端共享视频任务列表、下载和排队取消权限。按 `GET /api/v1/video/capabilities` 查询目标机当前开放的模型和实测规格。

## H3 Motion Context

0.37.0 支持无首帧起拍和多张中间关键帧。沿用原 Motion 节点与配置。排空图片、视频和 ComfyUI 队列后只重启 Bridge，核对 `continuation.keyframes`、旧任务和结果。回退 0.36.0 前等待新任务结束，并将 Pi 视频插件恢复到 0.6.1。见[实测记录](../docs/h3-motion-context.md)。

0.36.0 支持每段独立的 `last_frame`，包括继承或替换参考图的续段。见[尾帧验收](../docs/h3-motion-context.md#8-0360-windows-尾帧验收)。从 0.35.0 升级沿用节点、配置、原链和维护脚本。排空三队列后只重启 Bridge，确认 `continuation.last_frame` 和已有结果。回退至 0.35.0 前先等带尾帧的任务交付完毕，旧版无法提交该参数。

0.35.0 支持[连续镜头](../docs/h3-motion-context.md)。新装默认关闭。启用后可在同一个 Omni 模型下逐段续写，按父段重试，选择一条路径拼成静音 MP4。普通视频不传 `continuation`。

启用前核对节点 v1.2.0 固定提交、与 Omni 共用的权重、输出目录、FFmpeg 与 ffprobe。先更新[单独安装的维护脚本](../docs/media-retention.md)并预览，再按[配置说明](../docs/configuration.md#h3-motion-context)在获准的空闲窗口启用。用 `video_capabilities` 和 `tools/list` 检查 `continuation`、`video_finalize`。节点检查在实际派发时执行，查询能力不会启动 ComfyUI。

回滚先停止新续写，等候选和拼接任务结束，保存需继续的链、对应版本及配置。优先关闭 `omni.motion.enabled`，保留兼容任务库和维护脚本。旧程序不能恢复新链或按新路径取片。不要手工清空 `data/motion-chains`。

## H3 Omni 普通视频

### 0.32.0 自定义成片尺寸与高清渲染（本地候选，尚未上线）

2026-12-26 在 Windows RX 7900 XTX 上，用候选执行图直接提交到现有 ComfyUI。每次先确认图片、视频和 ComfyUI 队列空闲。素材是合成几何图，首帧、尾帧和可选独立参考图都与内部画布等大。每条成片均经 Bridge 的 MP4 校验并用 FFmpeg 全流解码，H.264、24 fps、AAC 32 kHz 立体声。未更改正式 Bridge、ComfyUI 和配置。

| 模型与素材 | 交付尺寸 | 内部画布 | 帧数 | 素材总像素 | ComfyUI 秒 | 提交至取片并解码秒 | 专用 / 共享显存峰值 GiB |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: |
| DWD 首尾帧 | 1280×720 | 1280×736 | 124 | 1,884,160 | 111.93 | 127.40 | 23.24 / 3.29 |
| Omni 首尾帧＋1 图 | 720×1280 | 736×1280 | 124 | 2,826,240 | 345.62 | 347.85 | 23.39 / 3.48 |
| Omni 首尾帧＋1 图 | 720×1080 | 736×1088 | 192 | 2,402,304 | 450.18 | 451.18 | 23.45 / 4.56 |
| Omni 首尾帧＋1 图 | 1280×720 | 1280×736 | 192 | 2,826,240 | 536.07 | 537.51 | 23.25 / 5.09 |
| Omni 首尾帧＋1 图 | 720×720 | 736×736 | 124 | 1,625,088 | 177.92 | 180.18 | 23.21 / 5.03 |
| DWD 首尾帧 | 720×1280 | 736×1280 | 192 | 1,884,160 | 177.62 | 178.69 | 23.22 / 5.34 |
| Omni 首尾帧＋1 图 | 720×1280 | 736×1280 | 192 | 2,826,240 | 537.70 | 540.33 | 23.52 / 5.31 |

上表记录的是调整素材策略前验证的高清执行图。横屏 Omni 未另测 124 帧，方形 720×720 仅实测 124 帧。Omni 与 DWD 各用自己的样本估时，不以实测组合限制画幅。180 秒为慢速标记阈值。

Windows 普通视频默认按画幅生成约 480p 样片。Omni 和 DWD 都可自定义宽高，成片每帧最多 921,600 像素，例如 720×1280、960×960 或 1536×600。预设只作建议。Bridge 保留原图、槽位和顺序。单张超过 921,600 像素、预计超过 600 秒或缺少耗时实测时只提示，继续受理。720×1280 请求 10 秒仅验证了离线受理。素材不再为总像素预算缩小，显存和耗时可能高于历史样例。Omni 内部仍按原有 match 规则编码。

显存为 WDDM 约每秒采样的整卡观测值。首条 DWD 开始约 9 秒后才开始采样，且取片耗时包含修正 Windows 子目录分隔符后找回同一成片的时间，未重发。ComfyUI 秒数取执行记录，取片列含轮询、局域网下载与完整解码，不含上传和 Bridge 排队。这里的实测覆盖执行图，正式 HTTP、MCP、Pi 与画布端到端仍待上线复核。

保留历史记录，按需将[补充标定](hd-profiles.toml)一次性追加到候选私有 TOML。新行填写实际内部画布和帧数，耗时按取片列向上取整。旧 704×1280 实测仅用于原负载估时。缺少覆盖时仍允许提交，回执提示耗时未验证。升级前排空三队列，保留上一版本和配置用于回退。核对 `default_resolutions`、`max_output_pixels`、`recommended_image_pixels` 和 `advisory_seconds`。

### 0.31.0 普通视频时长验收

2026-12-26，Windows RX 7900 XTX，隔离数据目录与回环 Bridge，共用原 ComfyUI。用合成几何机器人图片逐条提交，下表为 Bridge 受理至可取片的秒数，包含排队。四条 MP4 均经 FFmpeg 全流解码，视频为 H.264、24 fps。有声片为 AAC、32 kHz 立体声，音画时长一致。结果不代表所有画幅和时长的组合均已实测。

| 模型和素材 | 成片 | 请求 | 实际帧 / 秒 | 声音 | 总耗时 |
| --- | --- | --- | --- | --- | ---: |
| DWD 首尾帧 | 486×864 | 10 秒 | 243 / 10.125 | 有 | 100.80 |
| DWD 单尾帧 | 480×480 | 48 帧 | 56 / 2.333 | 无 | 19.58 |
| Omni 单参考图 | 486×864 | 10 秒 | 243 / 10.125 | 有 | 228.85 |
| Omni 首尾帧和一张参考图 | 864×486 | 10 秒 | 243 / 10.125 | 有 | 269.54 |

最后一条横屏记录的内部尺寸为 864×480。新增一条同画幅实测档，`resolution = "864x486"`，`frames = 243`，`prepared_pixels = 1259712`，`conditioning_pixels = 1244160`，`seconds = 270`。回退到 0.30.0 时须同时恢复旧配置。其他档位沿用原值。10 秒的 DWD 720×1280 因渲染像素乘帧数超限，提交前返回建议尺寸 504×896。

在候选 Bridge 上验证默认 124 帧与自定义时长的 24 fps MP4，成片带可解码的 32 kHz 立体声 H3 生成音轨。单首帧、单尾帧和双帧用 `h3-omni-hybrid-v1`，纯参考图与混合参考用 `h3-omni-multiref-hybrid-v1`。原图、槽位与顺序直接通过原生 API 提交。

在目标机完成空队列出片测试后，在私有 TOML 的 `[omni]` 中启用 `multiref_enabled`，再添加一组或多组 `[[omni.image_resource_limits]]`。每组填写实际交付帧数 `frames`（省略为 124）、该次实测的内部网格 `resolution`、任务副本总像素 `prepared_pixels`、模型实际编码总像素 `conditioning_pixels`、端到端耗时上界 `seconds`。每组数字来自同一组通过的样例。用 Windows WDDM 每秒采样专用和共享显存，记录出片的峰值、耗时和解码规格。耗时从空队列受理计到可取片，0.32.0 起超过 600 秒仅提示，超过 180 秒标为慢速。已受理任务按原执行流程完成。使用实测档位的实例由同一 API 给出默认尺寸、预设和标定记录。

测试 Bridge 使用独立数据和回环端口。正式切换前排空图片、视频和 ComfyUI 队列，只用现有管理脚本停止和启动 Bridge。保留上一版 app 与配置作为回滚入口，并核对 ComfyUI 监听进程和旧结果。调用方约定见 [Windows 普通视频 API](../docs/native-jobs.md#windows-普通视频)。

## H3 DWD 两步帧引导视频

原生工作流 `h3-dwd-fl2va-v1` 独立于 Omni。MCP 显式选 `minimax-h3-dwd`。传首帧 PNG、尾帧 PNG 或两帧，固定两步，默认交付 124 帧、24 fps，默认包含 32 kHz 立体声。需要静音时传 `generate_audio: false`。独立参考素材使用具备对应能力的 Omni。

- 在同一个 ComfyUI 的 `custom_nodes` 安装 [ComfyUI-piFlow v1.4.4](https://github.com/Lakonik/ComfyUI-piFlow/tree/d36494a309254a44c175b558abc7cd0719e78082)，固定提交 `d36494a309254a44c175b558abc7cd0719e78082`。停机前排空 Bridge 和 ComfyUI 队列，从原 `Start-ComfyUI.cmd` 入口重启一次加载节点。核对 `DWD Decode`、`Load LakonLab Adapter` 和 `pi-Flow Scheduler` 的节点信息。
- 在已有模型目录保留 `diffusion_models/minimax_h3_fl2va_pruned_int8_convrot.safetensors`、`loras/pi_h3_1_5_2step_dwd_adapter_int8_convrot.safetensors`、`qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors` 和 `minimax_h3_video_vae_int8_convrot.safetensors`。视频 VAE 用于帧引导编码。DWD 节点直接还原视频帧，默认音轨由同一采样结果经 `minimax_h3_audio_vae_fp32.safetensors` 解码。采样仍用实测的 Euler 和固定参数。
- 用回环候选 Bridge、独立数据和生产 ComfyUI 完成测试。按目标机出片实测登记 `[[h3_dwd.resource_limits]]`，每条填写 `resolution`（实际内部画布）、`frames`（实际帧数，省略为 124）和覆盖目标机切换冷跑的整数 `seconds`。0.32.0 起这些记录仅用于估时，配置格式沿用原值。仅为通过实测的目标机打开 `[h3_dwd].enabled`。取片复用已有 ffprobe，可用 `[video].ffprobe_path` 指定，继续兼容 `[omni].ffprobe_path`。
- 发布按固定 Git 提交构建，沿用正式 Bridge 的独立 Python 环境、锁文件和数据目录。排空后由 `bridge.ps1` 切换并核对两个端口、健康、免密能力接口和既有结果。只需要停止新增 DWD 请求时可禁用 `[h3_dwd].enabled` 后重启 Bridge。回退整个版本时恢复上一版 app 和部署配置，保留数据。

### 0.28.0 H3 DWD 自定义尺寸验收

2026-12-25 在 Windows RX 7900 XTX、ComfyUI 0.50.0 和 paired AIMDO 环境使用回环候选 Bridge，通过 MCP 从空队列逐条提交合成图形首尾两帧。配置沿用 864×486、486×864、720×1280 的 80、80、105 秒实测档。三条成片均完整解码，交付 124 帧、24 fps，默认 AAC 音轨为 32 kHz 立体声且有非零信号。表中耗时从受理到可取片，显存按 WDDM 计数器采样。

| 请求与成片尺寸 | 内部渲染尺寸 | 处理后素材像素 | 可取片（秒） | 专用 / 共享显存峰值（GiB） |
| --- | --- | ---: | ---: | ---: |
| 576×1024 | 576×1024 | 1,179,648 | 64.56 | 23.40 / 2.51 |
| 700×700 | 672×672 | 903,168 | 48.58 | 23.40 / 2.48 |
| 1280×720 | 1280×704 | 1,798,830 | 104.46 | 23.42 / 3.29 |

`1024×1024` 在提交前触发 `render_pixel_frames` 上限，返回 `resolution_unavailable` 和同画幅建议 `958×958`。三条已测尺寸沿用现有档位给出的 105 秒估算。

### 0.27.0 H3 DWD 首尾帧与音轨验收

在原 Windows RX 7900 XTX、ComfyUI 0.50.0 与 paired AIMDO 环境用隔离 Bridge 验收。所有视频均通过 MCP 提交、查状态和取片，核对为 124 帧、24 fps。默认有声样片逐条解码 AAC，确认 32 kHz 双声道及非零声音信号。静音样片验证 MP4 没有音频流。

| 引导与音轨 | 成片尺寸 | 端到端（秒） | 专用 / 共享显存峰值（GiB） |
| --- | --- | ---: | ---: |
| 单首帧，默认音轨 | 486×864 | 38.42 | 23.43 / 2.91 |
| 单尾帧，默认音轨 | 486×864 | 37.49 | 23.39 / 2.91 |
| 首尾双帧，默认音轨 | 864×486 | 45.52 | 23.40 / 2.91 |
| 首尾双帧，`generate_audio: false` | 486×864 | 44.49 | 23.42 / 2.98 |
| 首尾双帧，默认音轨 | 720×1280 | 103.18 | 23.42 / 3.26 |

双帧样片第 0 帧的蓝球出现在左侧，最后一帧出现在右侧。单尾帧样片在片尾符合右侧引导。三种尺寸沿用正式档位，单帧像素预算为 414,720、414,720、901,120，双帧总预算翻倍。约 480p 准入估算为 80 秒，竖屏 720p 为 105 秒。实测在已运行的正式 ComfyUI 上完成，原节点、采样参数和显存配置沿用现有部署。

### 0.26.0 H3 DWD 静音实测

2026-12-25 在 Windows RX 7900 XTX、ComfyUI 0.50.0 与 paired AIMDO 环境测试。原启动入口加载固定 piFlow 节点后，回环候选 Bridge 依次运行 Omni → DWD → ChatR v0.2 → DWD → Omni，再运行 DWD 冷热对照和两个约 480p 档位。窗口内只使用这一套 ComfyUI。测试通过 MCP 提交和续查，当时的 0.27.0 使用原生 Bearer 下载与校验结果。ChatR 首次通过后用了实际 ComfyUI 执行 ID 重查权重和回执，随后在同一 ComfyUI 进程续跑。

| 任务 | 交付尺寸 | 端到端（秒） | 专用 / 共享显存峰值（GiB） | 交付 |
| --- | --- | ---: | ---: | --- |
| Omni 首帧冷跑 | 864×486 | 131.51 | 23.77 / 1.00 | 32 kHz 立体声 AAC |
| DWD 从 Omni 切入 | 720×1280 | 96.17 | 23.51 / 3.26 | 静音 MP4 |
| ChatR v0.2 fast | 768×768 | 13.58¹ | 23.58 / 2.83 | PNG |
| DWD 从 ChatR 切入 | 720×1280 | 97.30 | 23.41 / 3.26 | 静音 MP4 |
| Omni 从 DWD 切回 | 864×486 | 129.49 | 23.71 / 1.04 | 32 kHz 立体声 AAC |
| DWD 再从 Omni 切入 | 720×1280 | 95.07 | 23.41 / 3.26 | 静音 MP4 |
| DWD 同尺寸热跑 | 720×1280 | 79.99 | 23.44 / 3.26 | 静音 MP4 |
| DWD 竖屏样片 | 486×864 | 37.44 | 23.39 / 2.91 | 静音 MP4 |
| DWD 横屏样片 | 864×486 | 36.43 | 23.41 / 2.91 | 静音 MP4 |

¹ ChatR 耗时为受理至 Bridge 校验完成。其他行从提交计至下载完成。视频全部通过逐帧解码，为 124 帧、24 fps、表列尺寸。显存为 WDDM 每秒采样。DWD 各任务的高利用率样本板卡功率中位数为 378–401 W，热点峰值最高 91 °C。四次 720p 的共享显存峰值均为 3.26 GiB，切回 Omni 后峰值为 1.04 GiB。早期独立环境的 720p 冷跑为 102.65 秒、热跑为 63.40 秒，本轮交替负载后热跑为 79.99 秒。两组热跑的耗时差异未经同输入对照确认。

| 正式单首帧档位 | 渲染尺寸 | 首帧副本像素预算 | 准入估算（秒） |
| --- | --- | ---: | ---: |
| 486×864 | 480×864 | 414,720 | 80 |
| 864×486 | 864×480 | 414,720 | 80 |
| 720×1280 | 704×1280 | 901,120 | 105 |

约 480p 的两档估算留出切换模型的加载余量，实测记录为热机换尺寸。720p 的估算覆盖 102.65 秒的已测冷跑。候选实例确认带尾帧、独立参考图或未验证尺寸的 DWD 请求会被拒绝。同一个幂等键更换视频模型返回冲突。DWD 正式开放单首帧，音轨、单尾帧、方形及其他分辨率须另行验收。

另在同一 ComfyUI 用实验执行图直接接入首尾两张合成引导图，486×864 出片用时 42.61 秒，完整解码为 124 帧、24 fps 的静音 MP4。本次只验证该组合可以出片，正式 Bridge 的 DWD 输入仍限单首帧。

## UNI 模型切换

先核对[权重及固定参数](../docs/configuration.md#chatr-后端切换)。在部署配置 `config/windows.toml` 的现有 `[qwen_image]` 下设置 `chatr_backend = "90k"`（默认）或 `"v0.2"`。保留 `default_model = "chatr-omni"`、`scoped_edit_miopen = true` 和编辑节点。排空队列后用 `bridge.ps1 restart`，复查状态和执行记录中的主权重。切回时只改同一项，无需改客户端或重启 ComfyUI。

直接调用 MCP 的 `image_generate` 默认等待 180 秒，可传 1–180 秒。等待超时后用原任务 ID 续查。Pi 图片插件继续使用异步提交和轮询，见 [MCP 接入](../docs/mcp.md#pi-客户端)。

调用方通过 `image_generate` 或 `image_submit` 显式传 `"pose_control": true` 来请求 PoseStudio。Bridge 不识别深度图，图片张数只用于匹配当前工作流。ChatR Omni v0.2 的 `fast` 和 `quality` 在恰好两张参考图时支持该开关。普通 UNI 编辑支持 1–10 张参考图。[完整调用示例](../docs/mcp.md#用姿态参考深度图编辑)

默认 `chatr-omni` 对应部署选中的 ChatR Omni，`fast` 8 步，`quality` 35 步。原版用 `qwen-image-2.1`，`fast` 6 步，`quality` 40 步。省略档位时 ChatR 用 `fast`，原版随 `[qwen_image].uni_default_preset`，缺省为 `quality`。在现有 `[qwen_image]` 下使用 `default_model = "qwen-image-2.1"` 切换默认模型，恢复用 `"chatr-omni"`。保留现有编辑编码器设置。排空后用 `bridge.ps1 restart`，重连 MCP。无需重启 ComfyUI。

计划任务继承交互登录限制。没有已登录的桌面时，手工运行该任务可能不启动进程。确认没有监听或正在加载的后端，再通过 Win32_Process.Create 从 E:\ComfyUI 执行 `cmd.exe /d /c "E:\ComfyUI\Start-ComfyUI.cmd <NUL > E:\ComfyUI\stage\comfy-task.log 2>&1"`。独立会话复查进程、端口和系统信息，不要重复启动。

## 实机烟测

从待验收 checkout 的 `windows\` 目录运行 `E:\ComfyBridge\.venv\Scripts\python.exe -B .\test_ensure.py NativeEnsureTests -v`，会用临时目录和空闲端口测试冷启动、两个独立调用方并发、退出后复用、空闲停止与再次启动。这个测试只用 CPU。

验证真实后端时，先在 Windows 上读取 `(Invoke-RestMethod 'http://127.0.0.1:8188/prompt').exec_info.queue_remaining`。队列为空且宿主可用时执行下面的文生图命令。隔离 Bridge 要显式传入 `--url` 指向候选 Bridge 的回环地址，并把 `--output-dir` 指向本次验收目录。前后比较 `Get-Process -Id (Get-NetTCPConnection -LocalAddress 127.0.0.1 -LocalPort 8188 -State Listen).OwningProcess | Select-Object Id,StartTime`，可确认复用同一实例。真实冷启动留到后端原本已停、GPU 空闲且允许生成时执行同一命令，再核对 `startup.json` 的 `listener_instance` 和取回的 PNG。

```powershell
$py='E:\ComfyBridge\.venv\Scripts\python.exe'
$app='E:\ComfyBridge\app'
& $py "$app\windows\smoke.py" --url http://<Windows-LAN-IP>:8787 --output-dir E:\tmp\comfybridge-smoke
& $py "$app\windows\smoke.py" --edit "$app\examples\robot.png" --url http://<Windows-LAN-IP>:8787 --output-dir E:\tmp\comfybridge-smoke
& $py "$app\windows\smoke.py" --video "$app\examples\robot.png" --url http://<Windows-LAN-IP>:8787 --output-dir E:\tmp\comfybridge-smoke
```

用 `--model chatr-omni` 或 `--model qwen-image-2.1` 选模型，分别加 `--preset fast` 或 `--preset quality`。可传 `--edit robot.png palette.png` 验双图。省略模型和档位使用部署默认值。

### 0.25.1 H3 Omni 生成音轨实测

2026-12-25 在 Windows RX 7900 XTX、ComfyUI 0.50.0 上使用隔离 Bridge 和图片参考验收。两条普通视频工作流均恢复 H3 音频 VAE 解码和 MP4 封装。每条成片均核对 124 帧、24 fps 和 32 kHz 立体声 AAC，并完整解码确认音轨含声音。耗时从提交计至下载结束，显存来自 WDDM 每秒采样。

| 成片 | 验收组合 | 工作图像素 | 模型编码像素 | 端到端（秒） | 专用 / 共享显存峰值（GiB） |
| --- | --- | ---: | ---: | ---: | ---: |
| 864×486 | 默认横屏，单首帧 | 399,360 | 814,080 | 129.06 | 23.77 / 1.06 |
| 864×486 | 默认横屏，3 张参考图 | 442,368 | 442,368 | 127.09 | 23.69 / 1.20 |
| 864×486 | 默认横屏，首尾帧＋9 张参考图 | 1,388,544 | 1,419,264 | 142.95 | 23.61 / 2.91 |
| 720×1280 | 显式竖屏，单首帧 | 399,360 | 1,300,480 | 276.56 | 23.59 / 2.99 |
| 720×1280 | 显式竖屏，3 张参考图 | 442,368 | 442,368 | 258.77 | 23.42 / 3.04 |

横屏 11 张组合的测试起点已占用 2.91 GiB 共享显存，表中峰值包含这部分占用。5 条样片均在 600 秒内，720×1280 两条均超过 180 秒。准入预算沿用候选验收时的正式配置。竖屏和方形约 480p 的高图数组合、横竖屏 576 档、700×700 和单尾帧沿用 0.25.0 的静音验收记录，本轮未追加带声实测。

### 0.25.0 H3 Omni 实测资源预算

2026-12-25 在 Windows RX 7900 XTX、ComfyUI 0.50.0 和原有启动参数上，用隔离 Bridge 完成下列验收。耗时包含受理、渲染、校验和取片，表中取对应组合的观测上界并向上取整数秒。专用与共享显存是 WDDM 每秒采样的整卡观测峰值。所有交付均完整解码核对宽高、124 帧、24 fps 和静音视频流。

| 成片 | 验收组合 | 工作图像素 | 模型编码像素 | 端到端上界（秒） | 专用 / 共享显存峰值（GiB） |
| --- | --- | ---: | ---: | ---: | ---: |
| 864×486 | 首尾帧＋9 张参考图 | 1,388,544 | 1,419,264 | 143 | 23.70 / 1.58 |
| 486×864 | 首尾帧＋9 张参考图 | 1,388,544 | 1,419,264 | 144 | 23.51 / 1.54 |
| 480×480 | 首尾帧＋9 张参考图 | 1,409,024 | 1,050,624 | 77 | 23.39 / 1.51 |
| 700×700 | 双帧 | 819,200 | 1,312,768 | 160 | 23.54 / 1.51 |
| 1024×576 | 单首帧 | 399,360 | 989,184 | 174 | 23.76 / 1.69 |
| 576×1024 | 单首帧 | 399,360 | 989,184 | 173 | 23.40 / 1.66 |
| 576×1024 | 3 张参考图 | 442,368 | 442,368 | 164 | 23.38 / 1.66 |
| 720×1280 | 单首帧 | 399,360 | 1,300,480 | 276 | 23.61 / 3.05 |
| 720×1280 | 3 张参考图 | 442,368 | 442,368 | 259 | 23.57 / 2.94 |

三种画幅的约 480p 组合均通过 11 张素材的冷、热生成。横屏固定 864×486，首尾帧和素材总像素相同的 9 张小图与 4 张大图分别用时 142.78 和 141.69 秒，峰值专用显存为 23.70 和 23.64 GiB。带奇数边的 701×701 自动交付为 700×700，内部画布为 672×672。

放行条件按同一行联合比较渲染像素乘帧数、工作图像素和模型编码像素。图数受产品槽位约束。720×1280 的两种验收组合皆超过 180 秒，均在 600 秒上限内。

### 0.24.0 PoseStudio 参考图位置实测

2026-12-24，Windows RX 7900 XTX 和 ComfyUI 0.50.0 上，用 Bridge 0.24.0（`0f41ea3`）完成 12 次 MCP 生成和 5 次固定 seed 的 ComfyUI 执行图回放。验收使用独立 Bridge 任务库和合成素材，连接同一台 ComfyUI。画布为 512×512，换参考图顺序时同步更新提示词里的图片编号。核对了每个参考图槽位加载的 PNG 哈希、模型链路及结果 PNG 解码。

| 参考图数 | 深度图位置 | 档位 | `pose_control` | PoseStudio | ComfyUI 执行时间 |
| --- | --- | --- | --- | --- | --- |
| 2 | 第 1 张 | fast | `true` | 启用 | 19.02 秒 |
| 2 | 第 2 张 | fast | `true` | 启用 | 14.86 秒 |
| 2 | 第 2 张 | fast | `false` | 旁路 | 16.89 秒 |
| 3 | 第 2 张 | fast | `true` | 旁路 | 23.46 秒 |
| 3 | 第 3 张 | fast | `true` | 旁路 | 23.65 秒 |
| 2 | 第 2 张 | quality | `true` | 启用 | 40.10 秒 |

双图启用的 fast 固定 seed 对照中，两个位置都复现了样例的抬臂和分腿，构图和手臂角度略有不同。深度图在第 2 张且关闭开关时，样例出现多余手臂，双腿未跟随参考姿态。三图的两次固定 seed 对照均按原顺序读取全部参考图，主要姿态相近，头部等细节有差异。画面观察来自一组合成素材。表中耗时为各请求单次实测。

深度图位置不会改变 LoRA 的启用条件。需要 PoseStudio 时，用 ChatR Omni v0.2 双参考编辑并显式传 `"pose_control": true`。使用更多参考图时，全部参考图仍参与普通编辑。[MCP 参数与位置示例](../docs/mcp.md#用姿态参考深度图编辑)

### 初始 Windows 烟测

2026-12-10，实际 Windows / RX 7900 XTX，ComfyUI 0.48.0、保留 1 GiB 显存。以下是三次**单次端到端耗时**（提交、轮询、取件与校验），非吞吐基准：

- Qwen fast 512×512：MCP 文生图 6.8 秒，单图编辑 30.7 秒。都用第二个 MCP 连接取件，Pillow 实际解码 PNG，SHA-256 与服务器匹配。
- Omni 标准首帧：100.7 秒，从认证的 HTTP 入口取回 354276 字节 MP4。ffprobe 数到 H.264 768×448、124 帧、24 fps、5.167 秒，另含 32 kHz 双声道 AAC。该历史版本无令牌时返回 401。
- 单独重启 Bridge 后，同一成片回执、长度和哈希保持不变，ComfyUI 原 PID 未变。Mac 经临时 SSH 隧道完成 MCP 握手、枚举四个图片工具，并读回重启前的已完成图片状态；未改客户端。
- 按需启动增量验证：Windows 上用临时假后端分别跑了原生 argv 和批处理启动。两个 Bridge 进程并发时，仅启动一次，且能在两个发起进程退出后复用。独立 Bridge 用自动启动配置接入当时已运行的真实 ComfyUI，原 PID 不变，512×512 PNG 端到端验收耗时 8.9 秒。未停正式 ComfyUI 做真实模型冷启动。

本轮验收使用的按需启动源码在 `2158a15`。验收时正式 E 盘部署台账登记的是 `6494096`，本轮复核补丁尚待发布。
