# Ubuntu 端维护约定

- MCP 的 HTTP 和原生 stdio 共用四个生图工具和独立后台 worker，默认 Qwen UNI，可按部署启用 MiniMax H3 Image。HTTP 监听指定可信内网地址，校验 Host 和 Origin。stdio 由 Ubuntu 宿主按会话启动，stdout 专用于协议。共享 worker 通过 Bridge Monitor 检查 ComfyUI 环境，可按部署启用按需启动。主机唤醒继续走独立运维入口。
- 客户端通过 Ubuntu 的局域网 IPv4 直连 Bridge。监听解析只在启动时执行，状态与停止使用已记录的实际地址。ComfyUI 继续使用本机回环地址。
- ComfyUI 通过 `config/settings.toml` 的 `service.run_script` 启动；默认是 `service.comfy_dir` 下的 `run_comfyui.sh`。运行前先读脚本实时内容，保留其中 HSA、MIOpen、uv 及其他设备配置。
- 不得绕过原脚本直接执行 `python main.py`，不得修改 ComfyUI 的 uv.lock 或受保护的 PyTorch、ROCm 依赖。SDK 使用自己的 uv 环境，不需要这些依赖。
- 原启动脚本不一定有 stop/restart 参数，不得虚构。管理操作使用本包 `scripts/comfyui-service.sh`，先核实进程归属与启动标识，禁止按进程名批量结束。
- 后台实例必须独立于 SSH 和工具会话，记录 PID、启动标识、命令和日志，正确处理 stdin/stdout/stderr、进程组及 SIGHUP。启动后从独立连接复核 PID、LISTEN 端口和生成烟测。
- `status` 只读。就绪以当前进程和监听归属、恢复纪元、成功烟测与后续失效记录为准。GPU 指标不可读时保留 unknown。
- 普通停止不会中断健康的活动生成。恢复仅处理已验证归属的异常实例；优雅停止超时按既有策略升级信号，不结束无归属进程。
- 防睡眠是 Ubuntu 运维适配。只有实测 logind 或当前 GNOME 电源档位启用了定时休眠，提交和取图才要求获得对应 inhibitor。策略关闭、探测超时或不可读时继续生图。已进入挂起或恢复的门禁独立生效。
- 防睡眠 lease 关联持有进程身份；年龄只报警，不能按时间强行释放活跃 lease。队列清空且无持有者后按宽限期释放。
- 仅在明确要求系统托管或登录自启时引入 systemd 等常驻配置。整理代码或读取文档不代表授权启动、唤醒、生成或重启服务。

## 模块边界

- Qwen UNI 和 MiniMax H3 Image 生图任务通过 `GenerationRuntime` 获取就绪、提交保护和实例证据。Ubuntu 适配位于 `operations/runtime.py`。人工启停、睡眠恢复和按需启动共用 `operations/environment_monitor.py`，图片、视频和烟测的双指标温控共用 `operations/comfyui/thermal_monitor.py`。
- `operations/comfyui/render_probe.py` 共用生图的快照校验、编译器和 ComfyUI 客户端，单独保存烟测状态。改动烟测或就绪行为时，同步核对当前实例、恢复纪元和失效记录的回归测试。
- `gateway/` 管理协议、原生任务队列与派发。`workflows/` 管理各工作流执行，Qwen 结果保留归 `workflows/qwen_uni/`。`operations/` 的子包分别负责 Bridge、ComfyUI、睡眠门禁、硬件和周期维护。

## MiniMax H3 Image 工作流

- `workflows/h3_image/` 维护静态图片执行图、参考图编码预算和派发前的节点检查。`minimax-h3-image` 走 HTTP MCP 和 stdio 的共享任务队列。两个档位都采用 6 步 Euler/simple、CFG 1。
- 目标机通过 `h3_image.max_images` 和编码像素预算限定日常编辑。调整上限时对照同一硬件、画布、参考图规模和单张端到端耗时。当前正式机的配置见[实机验收记录](../docs/mcp-rollout.md)。

## Qwen uni 工作流

- Qwen UNI 维护默认 90K 快照 `workflows/chatr-omni-90k/` 和 v0.2 快照 `workflows/chatr/`，由 `[qwen_image].chatr_backend` 选择，对外只用 `chatr-omni`，原版 `qwen-image-2.1-unified.json` 保留在 workflows/。文生图和编辑保留各自的接口别名，每个后端共用一份快照。保留 `workflows/` 作为 UNI SDK 的快照和清单目录。测试导出、单档位副本和部署临时文件用后清理。清理限于 Bridge 项目和部署目录，保留 ComfyUI 用户工作流、自定义节点及其他项目文件。
- 文生图和编辑均按 `model` 选快照，按 `preset` 选 `fast` 或 `quality`。`chatr-omni` 默认 fast 为 Turbo LoRA 8 步、CFG 1，quality 关闭 Turbo，35 步、CFG 5，两档均用 ModelSamplingFlux。`qwen-image-2.1` 为原版 UNI，fast 为 Pruna LoRA 6 步，默认 quality 关闭加速 LoRA、40 步，均为 CFG 1。四种组合均为 KSampler、simple、denoise 1，ChatR Omni v0.2 使用 er_sde，90K 和原版使用 Euler，负向提示词为空。
- 改动工作流、预设或编译器后，离线比较 90K、v0.2 和原版各自两档的文生图与编辑执行图。获准实机验收时，用 MCP 分别跑两个模型各自 fast、quality 的文生图和编辑，解码 PNG，并核对 ComfyUI 执行记录中的权重、采样器、步数、CFG、LoRA 分支和参考图数。

## H3 Omni 工作流

- Bridge 自有 H3 Omni hybrid 执行图、编译与守护代码。两个入口默认 768×448、124 帧、24 fps，原首尾帧入口的首帧兼作角色参考。混合参考须显式启用，自定义尺寸仅按目标机实测通过的范围配置放行。
- Bridge 独立校验节点能力、素材和资源上限。Toonflow 二次开发只执行明确的前端交互限制，H3 Omni 的图片上限为首帧、尾帧和参考图合计 11 张。前端传递原始尺寸与素材并展示后端错误，使用建议通过 skill 或说明提供。
- 发布时在目标 Comfy 服务器检出固定提交，用独立 Python 环境和锁文件构建。目标机配置、模型、ComfyUI 依赖与运行数据由部署环境提供。
