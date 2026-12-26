# 高优先级注意事项

- **完成无头适配并通过真实验收前，禁止正式启用 Ubuntu 无头模式。** 保留图形启动目标，不持久禁用 GNOME 显示管理器。经用户明确授权的临时无头测试须保留 SSH 访问和恢复桌面的路径。
- 无头适配须将 GNOME 的空闲挂起策略迁移到系统级，并将现有 `sleep_guard` 改为不依赖 GNOME 会话的系统级 inhibitor，继续保护请求提交、排队和生成。正式切换前，实测忙时防睡眠、空闲自动挂起、Mac 经 Wake-on-LAN 唤醒、SSH 恢复，以及现有睡眠恢复单元恢复 ComfyUI 并真实出图。

# 工作约定

- 根项目持有工作流模块、任务网关、SDK 和 CLI，windows/ 和 ubuntu/ 分别维护平台部署。Bridge 的 runner、编译器和版本化快照从同一检出构建。外部通过原生 HTTP 或 MCP 接入。
- Ubuntu 包使用 Python 3.12 和 `uv.lock`；不添加 PyTorch、ROCm 或 ComfyUI 运行时依赖。
- ComfyUI 必须通过用户现有 `run_comfyui.sh` 启动，先阅读脚本与 Ubuntu 包约定；不得绕过 HSA/MIOpen/uv 配置或修改受保护依赖。
- 后台进程须脱离调用会话、关闭 stdin、重定向输出，提供启动、停止、重启和状态检查；发信号前核对 PID、启动标识与端口归属。仅明确授权后新增系统托管配置；用户于 2026-11-06 已授权本项目的硬件监控、邮件报警与睡眠恢复 systemd 单元。
- 未明确要求时，验证只运行离线测试，不唤醒主机、不重启服务、不提交真实生成任务。
- 不提交真实配置、SSH 密钥、用户提示词、聊天记录、参考图、生成图、历史任务或回执。示例仅使用合成几何图片和文档示例地址。
- 修改参数与工具行为时同步中文文档。不要重新开放任意步数、CFG 或负向提示词。默认使用 ChatR Omni 90K fast，固定组合见下文。
- **运维变更必须同步运维文档。** 涉及部署、服务入口、配置、启停、巡检、清理或回滚时，交付前须更新 `/Users/hoholiday/.orca/bots/novia/hoho-person-workspace/my_services/` 下的对应文档。本项目对应 `comfybridge/README.md`。按实测和部署状态记录，区分已推送的源码与已上线的版本。

## Qwen uni 工作流

- 单机部署只维护当前模型名、档位、配置和任务格式。参数变化时同步更新调用方和 Skill，删除废弃的接口、别名和历史数据适配逻辑。

- Qwen UNI 维护默认 90K 快照 `workflows/chatr-omni-90k/` 和 v0.2 快照 `workflows/chatr/`，由 `[qwen_image].chatr_backend` 选择，对外只用 `chatr-omni`，原版 `qwen-image-2.1-unified.json` 保留在 workflows/。文生图和编辑保留各自的接口别名，每个后端共用一份快照。保留 `workflows/` 作为 UNI SDK 的快照和清单目录。测试导出、单档位副本和部署临时文件用后清理。清理限于 Bridge 项目和部署目录，保留 ComfyUI 用户工作流、自定义节点及其他项目文件。
- 文生图和编辑均按 `model` 选快照，按 `preset` 选 `fast` 或 `quality`。`chatr-omni` 默认 fast 为 Turbo LoRA 8 步、CFG 1，quality 关闭 Turbo，35 步、CFG 5，两档均用 ModelSamplingFlux。`qwen-image-2.1` 为原版 UNI，fast 为 Pruna LoRA 6 步，默认 quality 关闭加速 LoRA、40 步，均为 CFG 1。四种组合均为 KSampler、simple、denoise 1，ChatR Omni v0.2 使用 er_sde，90K 和原版使用 Euler，负向提示词为空。
- 改动工作流、预设或编译器后，离线比较 90K、v0.2 和原版各自两档的文生图与编辑执行图。获准实机验收时，用 MCP 分别跑两个模型各自 fast、quality 的文生图和编辑，解码 PNG，并核对 ComfyUI 执行记录中的权重、采样器、步数、CFG、LoRA 分支和参考图数。

## H3 Omni 工作流

- Bridge 自有 H3 Omni hybrid 执行图、编译与守护代码。普通视频默认 124 帧、24 fps，Windows 最多请求 10 秒或 240 帧，按 5 + 17k 帧向上对齐并原长交付，原首尾帧入口的首帧兼作角色参考。Windows 普通视频默认按画幅生成约 480p 样片。Omni 和 DWD 都可自定义宽高，成片每帧最多 921,600 像素，例如 720×1280、960×960 或 1536×600。预设只作建议。Bridge 保留原图、槽位和顺序。单张超过 921,600 像素、预计超过 600 秒或缺少耗时实测时只提示，继续受理。Ubuntu 默认 768×448。混合参考须显式启用。
- Bridge 独立校验节点能力、素材和资源上限。Toonflow 二次开发只执行明确的前端交互限制，H3 Omni 的图片上限为首帧、尾帧和参考图合计 11 张。前端传递原始尺寸与素材并展示后端错误，使用建议通过 skill 或说明提供。
- 发布时在目标 Comfy 服务器检出固定提交，用独立 Python 环境和锁文件构建。目标机配置、模型、ComfyUI 依赖与运行数据由部署环境提供。
