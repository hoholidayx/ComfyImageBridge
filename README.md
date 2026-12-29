# ComfyImageBridge

在 ComfyUI 所在的主机运行工作流网关。Qwen UNI 和可按实例启用的 MiniMax H3 Image 通过 MCP 生成 PNG，H3 Omni 和按实例启用的 H3 DWD 通过原生 HTTP 或 MCP 排队并取回 MP4。执行代码和工作流快照由同一仓库维护。

公共 SDK、CLI、工作流、队列和网关位于仓库根项目。正式环境见 [Windows 部署](windows/README.md)，另保留 [Linux 适配](ubuntu/README.md)。

Bridge 使用独立 Python 3.12 环境和根目录 `uv.lock`。MCP 是可选依赖，工作流 SDK / CLI 仍可单独运行。ComfyUI、模型和受保护的 GPU 依赖由原有环境管理，Windows 使用 `Start-ComfyUI.cmd`，Linux 保留 `run_comfyui.sh`。

Windows 原生最小部署放在 E 盘，复用同一套工作流并连接现有 ComfyUI；不安装第二套 GPU 环境。见 [Windows 安装、接口及实测](windows/README.md)。

用 `model` 选择图片模型。省略模型和档位时默认使用 ChatR Omni 快速档。ChatR 与原版 UNI 用 `preset` 选档位。[模型和档位](docs/configuration.md#uni-模型和档位)

| 模型 | `fast` | `quality` |
| --- | --- | --- |
| `chatr-omni` | Turbo 8 步（默认） | 35 步，CFG 5 |
| `qwen-image-2.1`（原版 UNI） | Pruna 6 步 | 40 步，CFG 1（默认） |
| `minimax-h3-image`（按实例启用） | 原生 6 步 | 同一套原生 6 步，建议省略档位 |

H3 Image 支持文生图和有序多图编辑，适合快速生成 2K 大图，也可用于尝试与 ChatR 不同的画风。当前单边最多 2048 像素，4K 交付需另行放大。提示词按原图顺序引用 `<Picture 1>`、`<Picture 2>` 等。H3 拒绝 `pose_control: true`。模型启用状态和张数以实例工具说明为准。[Windows 九图配置](windows/h3-image.toml)已在 RX 7900 XTX 上验证。九图编辑优先用 `image_submit` 后台提交。

## 接入

内网客户端连接 `http://<Bridge 内网地址>:<端口>/mcp`。Ubuntu 上的宿主也可用 `comfy-image-mcp --transport stdio --root <部署目录>` 启动原生 stdio。两种传输共用后台 worker 和任务 ID。MCP 的 `image_generate` 默认最多等 180 秒取回 PNG。长任务可用 `image_submit` 提交，再用 `image_status` 和 `image_result` 续查。两种方式均支持文生图和有序参考图编辑。ChatR 和原版 UNI 均支持最多 10 张参考图。启用 `minimax-h3-image` 后可显式选择，参考图数量和编码像素受实例配置限制。用 MCP `tools/list` 查看提交工具的 `model` 枚举和默认值。

框架保存完整附件和任务记录，按需向模型提供简短回执或附件引用。Linux 共享 worker 的 Monitor 管理 ComfyUI 派发前检查、任务温控和按需启动，人工启停和睡眠恢复沿用同一运维逻辑。Linux 按需启动默认关闭。Windows 默认按需启动，Bridge 自己启动的 ComfyUI [空闲 1 小时后释放显存](windows/README.md#空闲释放显存)。[环境监控与按需启动](ubuntu/README.md#共享-worker-环境监控与按需启动)

- `pose_control: true` 由调用方显式请求 PoseStudio。Bridge 不识别深度图。恰好两张图是 ChatR Omni v0.2 的 PoseStudio 启用条件之一，普通 UNI 编辑仍可传 1–10 张参考图。[MCP 工具与客户端示例](docs/mcp.md) · [客户端 Skill](skills/comfy-image-mcp/SKILL.md)
- Ubuntu 可选配 [Breeze 2 Q8 CPU 配音](docs/tts.md)，默认关闭，调用方式见 [Ubuntu 配音 Skill](skills/comfy-tts-mcp/SKILL.md)。Windows Bridge 不提供 TTS。Mac Studio 直连方案见 [TTS 审查与 Pi 插件迁移设计](docs/pi-tts-migration.md)。
- 可信局域网内，图片和视频无需 API Key 或令牌。H3 视频的 HTTP MCP 与原生 HTTP 共用队列和幂等键。调用 `video_capabilities` 查询可用模型和素材，再用 `video_submit`、`video_status`、`video_result`。默认 Omni，DWD 显式选 `minimax-h3-dwd`。Windows 普通片默认 124 帧，支持按秒数或帧数请求，最长请求 10 秒，向上对齐后交付最多 243 帧。[视频 Skill](skills/comfy-video-mcp/SKILL.md) · [H3 原生任务 API](docs/native-jobs.md) · [Toonflow 适配](docs/toonflow.md)

图片、视频与配音的单任务查询均可返回阶段、队列位置、耗时、可用的剩余时间区间及下一步操作。[任务状态与示例](docs/task-status.md)

## 开发

- [MiniMax H3 Image 独立接入与 Windows 九图验收](docs/h3-image-integration.md)
- [H3 Omni Motion Context 连续镜头与分支选片（Windows 可选）](docs/h3-motion-context.md)
- [Agent 直连 ComfyBridge 与 Pi 视频插件重构方案（设计稿）](docs/agent-media-refactor.md)
- [二级目录与离线验证](docs/development.md)
- [协议、工作流和主机运维的依赖关系](docs/architecture.md)
- [来源与许可说明](NOTICE.md)

## Ubuntu 运维

- [安装、服务启停和运行数据](ubuntu/README.md)
- [配置与部署](docs/configuration.md)
- [硬件监控与睡眠恢复](docs/hardware-monitor.md)
- [故障排查](docs/troubleshooting.md)与[上线验收记录](docs/mcp-rollout.md)

包版本见根目录 `pyproject.toml`，部署时另记录 Git 提交。
