# Windows 原生最小接入

Bridge 用自己的 CPython 3.12 环境连接本机 ComfyUI，默认复用现有后端，也可在收到生成任务时按需启动。不需要 WSL、管理员、Torch 或第二套模型。新装默认监听 Windows 的局域网 IPv4 的 8787 端口，ComfyUI 后端仍是 `127.0.0.1:8188`。不修改 ComfyUI、GPU 驱动、防火墙、开机自启或 Pi/Orca 客户端。

## 目录与分工

- 把项目检出/发布到 `E:\ComfyBridge\app`（须含 `src`、`workflows`、`pyproject.toml`、`uv.lock` 和 `windows/`）。
- `config\windows.toml` 是本机配置；`data\` 保存队列、回执和用于取件的结果；`secrets\local.token` 是原生视频 API 的凭据，不入 Git。服务日志在 `logs\bridge.log`。图片、视频烟测的导出目录可单独指定为 `E:\tmp\comfybridge-smoke`。
- Linux 与 Windows 都调用同一个 Python 包的 `shared.queues`、工作流编译器、版本化快照、SQLite 任务队列、HTTP/MCP 协议和结果验证。从仓库根运行 `git archive --format=zip -o bridge.zip HEAD src workflows examples tests/support pyproject.toml uv.lock windows`，解压到 app。Windows 发布包不含 Linux 部署目录。
- Linux 运维脚本独立保留。Windows 不提供自动停止或重启 Comfy、热保护、硬件统计、休眠恢复、Breeze CPU TTS、原生 stdio、Omni 音视频参考或 retake。Windows 仍受系统和驱动本身的硬件保护。结果不会因请求中途失联而自动重新提交。

## 后端目录与迁移

保持现有自启策略。后端监听 `127.0.0.1:8188`，已有的 LAN 转发单独保留。确认两套 Bridge 队列及 ComfyUI 队列均为空，停止 Bridge，核对回环监听 PID、创建时间和命令再停后端。备份原任务 XML、启动脚本、YAML 和 TOML。同盘改名为 `E:\ComfyUI`，不移动其他盘内容或重装模型。

- 将原脚本改名为 `Start-ComfyUI.cmd`，ROOT 指向 `E:\ComfyUI`。使用 `runtime\python-rocm102\python.exe`、`--vram-headroom 1` 和 `--output-directory "%ROOT%\output"`。保留 MIOPEN_FIND_MODE=2 并清除全局 COMFYUI_ENABLE_MIOPEN。
- `runtime\ComfyUI_windows_portable\ComfyUI\extra_model_paths.yaml` 使用 `base_path: E:/ComfyUI/models`。Bridge 的 service 三个路径见 settings.example.toml，不同时配置 windows_args。auto_start 默认关闭。
- 原任务迁为 `ComfyUI-Local`，沿用主体、触发条件和设置，只保留一个可用入口。工作目录为 `E:\ComfyUI`，cmd.exe 参数为 `/d /c E:\ComfyUI\Start-ComfyUI.cmd 1>E:\ComfyUI\stage\comfy-task.log 2>&1`。用 Start-ScheduledTask 启动，核对回环进程路径、/system_stats 中 0.48.0、2.15.0+rocm10.2.0 和实际 argv，再启动 Bridge。
- 目录回滚需再次排空并停机，停用新任务，反向改名并恢复四份备份。单独回滚 Bridge 只换 app，保留现配置与数据。

## 安装、验证与启停

独立 Python 3.12 与 uv 的绝对路径按本机填写。安装脚本只写专用 Bridge 目录，使用同一份 `uv.lock`；不替换现有配置、令牌或 Comfy 的解释器。不要把共享目录/磁盘根传给安装脚本。脚本会限制该专用目录权限为本用户、SYSTEM 与本机 Administrators。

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

### 可选：按需启动 ComfyUI

在本机 `config\windows.toml` 将 `[environment_monitor]` 的 `auto_start` 改为 `true`。`[service]` 填绝对 `comfy_dir` 与已验证的 `run_script`（`.cmd`、`.bat` 或 `.ps1`），让原脚本继续管理 vram headroom 等参数。解释器不在 ComfyUI 便携目录旁时，另填绝对 `windows_python`，应与启动脚本实际调用的 `python.exe` 相同。若不使用脚本，可改填 `windows_args`，含 `main.py` 与原有参数，端口必须匹配 `base_url`。两种启动方式二选一。可配置 `startup_timeout_seconds`，默认 180 秒。

已有健康实例会直接复用；没有实例时并发生成请求共享一次启动，等监听进程身份、`/system_stats` 和 `/prompt` 校验通过后才把任务提交给 ComfyUI。占用端口且归属不符、启动失败或超时会报错，不杀进程或自动重启。日志在 `data\windows-comfyui\startup.log`。关闭该选项并重启 Bridge 即恢复只复用模式，不会终止已启动的 ComfyUI。

`startup.json` 与日志同目录，记录启动命令、工作目录、启动器和监听进程的 PID 与创建时间。启动失败时，同一命令的重试间隔从该次启动算起，取 `wait_timeout` 和 `startup_timeout_seconds` 中的较大值。期间探测到健康实例即可继续派发，下次掉线可重新启动。端口或权限被拒时，具体原因见 `logs\bridge.log`。正式配置保留原启动脚本中的 1 GiB 显存设置。

| 调用方 | 接口 |
| --- | --- |
| 图片工具 | MCP `/mcp`：`image_generate` 或 `image_submit` → `image_status` → `image_result`；通过 `images` 提交参考图。 |
| H3 Omni 视频 | [原生任务 API](../docs/native-jobs.md)：Bearer + Idempotency-Key 提交 `POST /api/v1/jobs`，在 `GET /api/v1/jobs/<id>` 查状态，完成后从 `.../result` 取 MP4。**不通过图片 MCP 工具**。 |
| Mac / LAN | 直接访问 `http://<Windows-LAN-IP>:8787/mcp`，用启动脚本打印的地址。Bridge 不改 Windows 防火墙；若系统防火墙拦截，检查可信局域网网络配置。 |

原生视频凭据仅放在获准客户端，**不要**抄到文档或聊天。图像/视频 MCP 返回任务应从对应接口取回；`data` 下原始回执不是客户端 API。开启多图或其它模型前另做验证。

### 从 0.18.x 升级

升级前把图片客户端切换到 `/mcp`，用 `tools/list` 获取模型。确认两个任务库与 ComfyUI 队列空闲。旧版先将 `[openai_images]` 的 `enabled` 设为 `false`，仅重启 Bridge，验证图片工具能提交、重新连接、续查和取图。升级到 0.19.0 后从私有配置移除整个旧表，保留 `[mcp]`、`[gateway.client_tokens]` 及模型配置。使用同一数据目录，已有任务继续按原 ID 查询。验证健康检查、视频接口认证和 MCP 回图。回退时排空并停止 Bridge，恢复上一版 app 及对应配置，再启动 Bridge。

## UNI 模型切换

升级前核对[权重及固定参数](../docs/configuration.md#uni-模型和档位)。保留 `scoped_edit_miopen = true` 和已安装的编辑节点。无需更改模型别名、LAN 监听或启动脚本。回退至 90K 时排空队列，停止 Bridge，按提交 `afc8e17` 恢复整套 app 后启动，保留独立配置、历史数据和 ComfyUI 工作流。

默认 `chatr-omni-90k` 对应 ChatR Omni v0.2（er_sde/simple），`fast` 8 步，`quality` 35 步。原版用 `qwen-image-2.1`，`fast` 6 步，`quality` 40 步。省略档位时 ChatR 用 fast，原版用 quality。只切换部署默认模型时，在现有 `[qwen_image]` 下使用 `default_model = "qwen-image-2.1"`，恢复用 `"chatr-omni-90k"`。保留现有编辑编码器设置。排空后用 `bridge.ps1 restart`，重连 MCP。无需重启 ComfyUI。

计划任务继承交互登录限制。没有已登录的桌面时，手工运行该任务可能不启动进程。确认没有监听或正在加载的后端，再通过 Win32_Process.Create 从 E:\ComfyUI 执行 `cmd.exe /d /c "E:\ComfyUI\Start-ComfyUI.cmd <NUL > E:\ComfyUI\stage\comfy-task.log 2>&1"`。独立会话复查进程、端口和系统信息，不要重复启动。

## 实机烟测

从待验收 checkout 的 `windows\` 目录运行 `E:\ComfyBridge\.venv\Scripts\python.exe -B .\test_ensure.py NativeEnsureTests -v`，会用临时目录和空闲端口测试冷启动、两个独立调用方并发和退出后复用。这个测试只用 CPU。

验证真实后端时，先在 Windows 上读取 `(Invoke-RestMethod 'http://127.0.0.1:8188/prompt').exec_info.queue_remaining`。队列为空且宿主可用时执行下面的文生图命令。隔离 Bridge 要显式传入 `--url` 指向候选 Bridge 的回环地址，并把 `--output-dir` 指向本次验收目录。前后比较 `Get-Process -Id (Get-NetTCPConnection -LocalAddress 127.0.0.1 -LocalPort 8188 -State Listen).OwningProcess | Select-Object Id,StartTime`，可确认复用同一实例。真实冷启动留到后端原本已停、GPU 空闲且允许生成时执行同一命令，再核对 `startup.json` 的 `listener_instance` 和取回的 PNG。

```powershell
$py='E:\ComfyBridge\.venv\Scripts\python.exe'
$app='E:\ComfyBridge\app'
& $py "$app\windows\smoke.py" --url http://<Windows-LAN-IP>:8787 --output-dir E:\tmp\comfybridge-smoke
& $py "$app\windows\smoke.py" --edit "$app\examples\robot.png" --url http://<Windows-LAN-IP>:8787 --output-dir E:\tmp\comfybridge-smoke
& $py "$app\windows\smoke.py" --video "$app\examples\robot.png" --token E:\ComfyBridge\secrets\local.token --url http://<Windows-LAN-IP>:8787 --output-dir E:\tmp\comfybridge-smoke
```

用 `--model chatr-omni-90k` 或 `--model qwen-image-2.1` 选模型，分别加 `--preset fast` 或 `--preset quality`。可传 `--edit robot.png palette.png` 验双图。省略模型和档位使用部署默认值。

2026-12-10，实际 Windows / RX 7900 XTX，ComfyUI 0.48.0、保留 1 GiB 显存。以下是三次**单次端到端耗时**（提交、轮询、取件与校验），非吞吐基准：

- Qwen fast 512×512：MCP 文生图 6.8 秒，单图编辑 30.7 秒。都用第二个 MCP 连接取件，Pillow 实际解码 PNG，SHA-256 与服务器匹配。
- Omni 标准首帧：100.7 秒，从认证的 HTTP 入口取回 354276 字节 MP4。ffprobe 数到 H.264 768×448、124 帧、24 fps、5.167 秒，另含 32 kHz 双声道 AAC。无令牌为 401。
- 单独重启 Bridge 后，同一成片回执、长度和哈希保持不变，ComfyUI 原 PID 未变。Mac 经临时 SSH 隧道完成 MCP 握手、枚举四个图片工具，并读回重启前的已完成图片状态；未改客户端。
- 按需启动增量验证：Windows 上用临时假后端分别跑了原生 argv 和批处理启动。两个 Bridge 进程并发时，仅启动一次，且能在两个发起进程退出后复用。独立 Bridge 用自动启动配置接入当时已运行的真实 ComfyUI，原 PID 不变，512×512 PNG 端到端验收耗时 8.9 秒。未停正式 ComfyUI 做真实模型冷启动。

本轮验收使用的按需启动源码在 `2158a15`。验收时正式 E 盘部署台账登记的是 `6494096`，本轮复核补丁尚待发布。
