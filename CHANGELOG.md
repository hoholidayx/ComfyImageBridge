# 变更记录

## 0.35.0 · H3 Omni 连续镜头（2026-12-29）

- Windows 可显式启用 [Motion Context](docs/h3-motion-context.md)。在 `video_submit` 用 `continuation` 逐段拍摄和重试，用 `video_finalize` 无重编码拼接选定路径。连续镜头为静音 MP4，普通 Omni 和 DWD 保留原有音轨与时长规则。
- 独立持久化每个候选的 AV latent、身份参考和单片。升级 Windows 维护脚本后，按链保护依赖，成功收尾或空闲到期才回收续写文件。片段和成片分别保留至少 7 天。
- 包含 0.34.1 以后已合入的取片过期处理。HTTP 和 MCP 在结果过期时均返回 `result_expired`。

## 0.34.0 · MiniMax H3 Image（2026-12-29）

- 显式选择 `minimax-h3-image` 时，MCP 公布当前实例的张数和编码预算。SDK、批量提交及 MCP 在提交前拒绝 H3 的 `pose_control: true`。ChatR 默认路由不变。
- 新 H3 结果在 `image_generate` 和 `image_result` 中返回执行图的 `sampling_config`，两个兼容档位共用原生 6 步。旧回执保持原样。
- 增加 [Windows 九图配置](windows/h3-image.toml)和显式 H3 验收入口。九图 1024² 与 1376×2048 均通过 [Windows 实机验收](docs/h3-image-integration.md#7-开发验收与回滚)。

## 0.32.0 · Windows H3 自定义成片像素上限（候选）

- Windows 普通视频默认按画幅生成约 480p 样片。Omni 和 DWD 都可自定义宽高，成片每帧最多 921,600 像素，例如 720×1280、960×960 或 1536×600。预设只作建议。成片短边达到 720 时，内部画布向上对齐 32 像素。
- Bridge 保留原图、槽位和顺序。单张超过 921,600 像素、预计超过 600 秒或缺少耗时实测时只提示，继续受理。实测档位用于估时。

## 0.31.1 · Windows 按需启动

- Windows 默认由生成请求拉起离线的 ComfyUI，已有健康实例直接复用。显式设置 `environment_monitor.auto_start = false` 可关闭。Ubuntu 默认值保持不变。

## 0.31.0 · H3 普通视频时长

- Windows Omni 和 DWD 支持 `duration` 或 `frames`，默认 124 帧。最多请求 10 秒或 240 帧，按 H3 原生帧格交付最多 243 帧。
- 预算、回执、状态和 MP4 校验统一使用对齐后的帧数。配套 Pi 视频 0.2.0、Toonflow 适配器 1.12.0、节点和 Skill 1.8.0。局部重拍入口暂停。

## 0.30.0 · 可信局域网直连

- 视频 MCP 和原生 HTTP 免密，旧客户端携带的 Authorization 头不再参与任务选择。视频任务列表、取片和排队取消对能访问 Bridge 的客户端开放。图片仍通过 MCP 直接取回 PNG。
- 视频请求键在同一实例共享。遇到多条同键的旧记录时，按任务 ID 查询和取片。`video_result` 返回下载路径，实际下载时才复核文件摘要。
- 先升级 Bridge，再更新只需地址的 Toonflow 适配器 1.11.0。见[迁移说明](docs/native-jobs.md#可信局域网接入)。

## 0.29.0 · Agent 直连 MCP

- HTTP MCP 增加带 Bearer 身份的 `video_capabilities`，按实例公布视频输入参数和状态结构。普通有声 Omni 兼容显式请求声音，DWD 可省略空参考数组。参数错误提示冲突字段和可用选项。[视频 Skill](skills/comfy-video-mcp/SKILL.md)
- 图片回执区分 PoseStudio 的受理条件和执行结果。图片与视频的 ID、提交及取件流程见 [MCP 快速接入](docs/mcp.md#agent-直接调用)。

## 0.28.0 · H3 DWD 自定义画幅和尺寸

- DWD 的预设和自定义尺寸共用实测资源校验，复用 Omni 的约 480p 试跑、偶数成片和 32 px 渲染对齐规则。现有 `resolution`、`seconds` 档位作为渲染负载上界，沿用已受理任务的工作流版本。
- 能力接口区分可提交的尺寸预设与实测档位。请求超限时返回触发项和保留画幅的尺寸建议。Windows 已验证 576×1024、700×700 和 1280×720 的双帧默认有声成片。[DWD 视频 API](docs/native-jobs.md#windows-h3-dwd-帧引导视频) · [Windows 实测](windows/README.md#0280-h3-dwd-自定义尺寸验收)

## 0.27.1 · H3 视频提交与回执修复

- Omni 的 MCP 视频请求可省略参考数组或传空数组。能力接口按实测预算公布默认画幅。DWD 在推断画幅时会以 `invalid_request` 拒绝损坏的 PNG。
- DWD 回执标明内部渲染网格调整。仅启用 DWD 的实例在图片排队状态中计入视频任务。DWD 图在进程内验证一次，沿用已受理任务的工作流版本。

## 0.27.0 · H3 DWD 首尾帧与默认音轨

- Windows DWD 支持单首帧、单尾帧和首尾双帧，沿用两步采样与 124 帧、24 fps 输出。原生 API 和 MCP 可传 `generate_audio`，省略时生成 32 kHz 立体声音轨，传 `false` 时交付无音轨 MP4。
- 视频回执记录音频选项。同一幂等键改变选项时返回冲突。可用 `generate_audio: false` 重放 0.26.0 的静音请求。[原生视频接口](docs/native-jobs.md#windows-h3-dwd-帧引导视频)

## 0.26.0 · H3 DWD 两步首帧视频

- Windows 可启用独立 `h3-dwd-fl2va-v1`，固定 piFlow 两步、124 帧、24 fps，验证静音 MP4。DWD 使用自己的实测尺寸、首帧预算和耗时估算。
- HTTP MCP 公布 `video_submit`、`video_status`、`video_result`。默认模型 `minimax-h3-omni`，显式选 `minimax-h3-dwd`。两个模型和原生 HTTP 共用 Bearer 客户端身份、任务队列、请求去重与取片。新增已认证的模型能力接口，保留 Omni 旧接口。[视频工具](docs/mcp.md#视频工具)

## 0.25.1 · 恢复 Windows H3 Omni 生成音轨

- 恢复 Windows H3 Omni 普通视频的默认生成音轨。两条图片工作流均交付 124 帧、24 fps 的有声 MP4，Bridge 取片时校验可解码的 32 kHz 立体声音轨。
- Windows 有声验收覆盖横屏 864×486 的单首帧、纯参考图及 11 张混合参考，以及竖屏 720×1280 的单首帧和纯参考图。[验收明细](windows/README.md#0251-h3-omni-生成音轨实测)

## 0.25.0 · Windows H3 Omni 普通视频

- Windows 支持单首帧、单尾帧、双帧、纯参考图和混合参考。启用实测资源档位后按画幅默认约 480p，预设和自定义尺寸共用像素预算，回执记录尺寸、调整原因和慢速状态。调用方可查询同一套实测规格。[原生任务接口](docs/native-jobs.md#windows-普通视频)

## 0.24.1 · PoseStudio 预检恢复

- PoseStudio 预检遇到 ComfyUI 临时连接故障时，MCP 任务会在派发等待时限内按原 ID 重试。确认缺少节点或权重时仍返回 `pose_control_unavailable`。

## 0.24.0 · PoseStudio 双参考编辑

- MCP、SDK 和 CLI 支持用可选的 `pose_control: true` 显式请求 PoseStudio。Bridge 不识别深度图。仅在 ChatR Omni v0.2 的 `fast` 和 `quality` 双参考编辑中生效，其他工作流或参考图数量忽略开关。

## 0.23.2 · 原版 UNI 默认档位

- `[qwen_image].uni_default_preset` 可为原版 `qwen-image-2.1` 选择省略档位时使用的预设。缺省为 `quality`，可配置为 `fast` 以使用 6 步 Pruna LoRA。MCP 与 SDK 使用同一部署设置。

## 0.23.1 · 共用图片校验规则

- 收敛生图入口、编译器和 MCP 工具说明使用的请求限制、模型别名和采样参数定义。公开参数、工作流执行图及部署配置沿用原约定。

## 0.23.0 · ChatR 后端切换

- 从 Git `afc8e17` 恢复 90K 工作流。部署项 `[qwen_image].chatr_backend` 默认 `"90k"`，可切回 `"v0.2"`。任务受理时固定后端，两个版本共用 `chatr-omni` 及原有两档。MCP 参数不变，OpenAI Images 保持关闭。

## 0.22.0 · ChatR 公开模型名

- ChatR Omni v0.2 的唯一模型 ID 为 `chatr-omni`。升级时同步修改部署配置和显式指定模型的调用方。省略模型继续走部署默认值，档位和工作流不变。

## 0.21.0 · MCP 同步等待与接口清理

- MCP `image_generate` 默认及最大等待时间改为 180 秒，超时后按原 ID 续查。Pi 图片工具和 Bridge 异步接口保持不变。
- H3 只派发当前编译器的任务，删除旧回执补值、旧运行时方法和运维模块转发。Ubuntu 的监控和恢复单元升级见[安装与管理](docs/hardware-monitor.md#安装与管理)。

## 0.20.0 · ChatR Omni v0.2

- 文生图和编辑使用 v0.2 INT8 ConvRot，fast 8 步、quality 35 步，采用 er_sde/simple。原版 UNI 与 H3 保持原有执行路径。[模型和档位](docs/configuration.md#uni-模型和档位)

## 0.19.0 · 图片客户端统一使用原生 MCP

- 移除 `/v1/models`、`/v1/images/generations`、`/v1/images/edits` 和旧的 `openai_images` 配置。见 [Windows 接入](windows/README.md)。
- 图片模型从 MCP 工具发现，参考图由客户端准备为有序 PNG。现有任务 ID、结果库、原生视频接口和 Ubuntu 配音工具保持可用。

## 0.18.1 · 统一使用当前图片接口

- 移除按步数选档、旧配置映射、旧队列指纹匹配、历史回执回填及已废弃的 Python 导入入口。重试按实际模型和档位校验。部署和客户端共用[同一份模型和档位说明](docs/configuration.md#uni-模型和档位)。

## 0.18.0 · ChatR 和原版 UNI 分开选模型

- 文生图与编辑都支持 ChatR 的 8 步 Turbo 和 35 步非加速版，以及 `qwen-image-2.1` 的 6 步 Pruna 和 40 步原版。MCP、OpenAI Images、SDK 和 CLI 共用模型映射。
- 移除 `chatr` 档位。新安装默认使用 ChatR fast，显式指定原版时默认使用原版 quality。

## 0.17.0 · 任务进度查询

- 图片与配音 MCP、原生视频单任务回执新增 `status_detail`，包括阶段、队列范围、实测进度、耗时和可用的剩余时间区间。共享 worker 接收 ComfyUI 事件，CPU 配音独立观测。更新宿主示例和两份 Skill。[字段与估时策略](docs/task-status.md)
- 2026-12-03，个人内网实例已部署发布提交 `4be9dee`，完成跨传输取件、视频解码、历史估时和原有数据核对。[实机验收](docs/mcp-rollout.md)

## 0.16.0 · H3 Omni 本地片段重拍

- 新增原生任务 `h3-omni-retake-v1`，支持完整选区参考、主体迁移和可选音频。按目标机实测的分辨率与帧数配置 `omni.retake_profiles`，默认关闭。[原生任务](docs/native-jobs.md)

## 0.15.0 · Breeze 2 CPU 配音

- 在原 HTTP MCP 和 SSH stdio 加入 `tts_submit`、`tts_status`、`tts_result`。Breeze 使用独立 CPU 队列和持久 WAV，不等待或启动 ComfyUI；音色 ID 只登记，功能默认关闭。
- 宿主从原始 MCP 取件，校验 WAV、摘要及会话回执，不把 Base64 投入模型上下文。新增按需加载的配音 Skill。[配音与接入](docs/tts.md)

## 0.14.2 · H3 Image 档位重放

- MCP 重放原 H3 Image 任务时可省略 `preset`。Bridge 匹配原档位并沿用原任务和 seed。新任务省略档位仍默认 `quality`，显式改档或修改其他输入继续返回 `request_conflict`。

## 0.14.1 · 入队保护与图片交付

- 休眠准备检查两份持久队列及受理中的请求，按需启动在执行原脚本前再次确认任务。温控在休眠被拒后继续保护原任务，先处理过热的运行项，再核查历史。
- SDK、归档和渲染烟测验证 PNG 压缩像素流及扫描行。旧结果取用时复核，确认损坏后按原 ID 返回 `output_invalid`。
- SDK 批次支持 MiniMax H3 Image 文生图和编辑。显式 seed 在批次内递增，省略时每个子任务随机一次。

## 0.13.1 · 图片交付校验

- SDK 下载时核对 PNG 数据块的 CRC 和文件完整性。共享 worker 归档及恢复任务时检查同一项，截断、损坏的产物记为 `output_invalid`。
- H3 Image 派发前同时检查权重和加载器选项，包括 CLIP 的 `minimax` 类型。节点不兼容时返回 `h3_image_unavailable`。

## 0.13.0 · MiniMax H3 Image 生图

- OpenAI Images、HTTP MCP 和 Ubuntu stdio 共用图片模型选择。默认 Qwen UNI，实例可启用 `minimax-h3-image` 进行文生图和有序参考图编辑。
- H3 使用原生 6 步采样，支持显式 2K 画布、编辑跟随首图和 MCP 固定种子。派发前检查槽位、编码像素预算和本机权重。
- 两种模型共用原任务库、幂等键、worker 和 PNG 恢复入口。同一请求 ID 改选模型返回冲突。

## 0.12.0 · 原生 stdio 与共享 worker

- Ubuntu 宿主可用 stdio 直接调用四个 Qwen UNI 工具。Streamable HTTP 仍是默认传输。同步调用与后台任务可跨连接、跨传输按原 ID 续查。
- 首个入口启动独立 worker。HTTP 与多个 stdio 会话共用任务库、MCP 并发名额和 GPU 派发。关闭客户端或停止 HTTP 后，worker 继续处理任务。
- 新增 `scripts/bridge-worker.sh` 管理 worker。验收脚本支持 `--stdio-root`，默认发现工具并查询未知任务。

## 0.11.0 · H3 Omni 音视频参考

- H3 Omni 混合工作流可按部署配置接收独立 WAV、无声 MP4 或两者，沿用原生任务接口和收单恢复流程。
- H3 新任务在完整 PNG 解码前检查按槽位计算的总像素，执行守护为运维记录每个任务的显存和可用内存摘要。
- MCP 连接说明标明 Qwen UNI 的三个生图工具、原任务 ID 续查与 H3 Omni 原生接口入口。同步客户端 skill、素材约束和运维说明。

## 0.10.1 · 网关与主机运维拆分

- 拆分协议、原生任务库、Qwen 生图任务库与共享 GPU 派发。原有任务可以直接读取和重放。
- ComfyUI 管理、睡眠门禁、硬件监控及 SMTP 各自归位。就绪读取当前实例和烟测证据，兼容旧回执。
- OpenAI Images 请求体读取限时 60 秒，超时返回 `408 image_upload_timeout` 并释放同步请求名额。

## 0.10.0 · 统一工作流网关

- Qwen UNI 和 H3 Omni 分模块维护。目标 Ubuntu 主机从锁定检出构建，Omni 执行图与 runner 随包发布。
- 新增 Omni 原生 HTTP 任务接口、持久排队、等待撤回和 MP4 取回。保留旧 MCP 生图契约。
- SDK、CLI 和 MCP 的 Qwen UNI 随机 seed 规则沿用此前调整。


- SDK、CLI 和 MCP 的每个新 UNI edit 统一分配随机 seed，即使请求显式提供固定值；文生图保留固定 seed 和默认 0。
- 实际执行图、采样记录、状态及输出回执使用同一 seed。编辑预览独立随机，批次记录各子任务的实际值；原请求重放和状态对账不会重新分配。
- MCP 继续排除参考图的已知来源 seed。此策略不修改手动 ComfyUI 或绕过 Bridge 的直接提交。

## 0.9.3 · 局域网直连

- 新部署在 Ubuntu 物理网卡的私网 IPv4 提供 MCP。多地址环境可显式指定地址。管理器记录并核对实际监听端点。
- 验收脚本支持通过网关指定 `--backend comfy`，核对工具清单后才提交任务，输出任务 ID 和 PNG 摘要。

## 0.9.2 · 按实际定时休眠保护生成

- 提交和取图按宿主的 logind 或 GNOME 定时休眠策略决定是否持锁。策略关闭或不可读取时继续执行。只有取得锁的提交才登记队列票据。
- 运维状态展示策略来源，已授锁的任务仍保护到排队或生成结束。增加无桌面、D-Bus 超时、当前电源档位、授锁拒绝和 PNG 交付回归。

## 0.9.1 · 生图与 Ubuntu 运维解耦

- 生图队列与 SDK 通过运行时接口执行准入检查、保护提交和回收结果。运维烟测独立保存回执，复用同一套 uni 快照校验和编译逻辑。
- 生产 MCP 入口组装单实例 worker 与定时清理；任务保留、服务退役记录和日志轮转各有独立入口。MCP 工具及现有任务、配置和结果目录保持兼容。
- 收窄渲染就绪凭据的代码依赖。首次升级到此版本需由运维入口重新完成烟测，后续单独修改邮件或日志逻辑可复用现有凭据。

## 0.9.0 · MCP 接入与 Ubuntu 保留策略

- 移除 Hermes 插件、安装脚本、专用 SSH 服务端和版本契约。保留标准 MCP、SDK / CLI、ComfyUI 管理、硬件监控和睡眠恢复。
- MCP 启动及运行期间自动清理终态任务、过期批次与退役回执，并轮转项目日志。旧配置使用新保留项的默认值。

## 0.8.2 · 单一 uni 工作流

- 文生图和编辑共用一个快照。fast 和 quality 都使用 uni 原生 KSampler、Euler/simple，分别是加速 LoRA 开 / 6 步和关 / 40 步。
- MCP 验收脚本支持 `--preset fast --edit`，可在同一服务复验两个 fast 入口。

## 0.8.1 · 默认 uni quality 40 步

Ubuntu MCP 和 SDK 的文生图、参考图编辑均默认使用 uni 的基础模型分支，Euler/simple、40 步、CFG 1。显式 fast 继续使用 6 步加速 LoRA。

## Ubuntu 0.8.0 · 内网 MCP 生图

- 提供独立的 MCP 生图提交、状态查询和 PNG 结果接口。每个任务生成一张图，编辑可附有序参考图。
- Ubuntu 后台保存任务身份和来源 seed。客户端断线后可续查，框架自行把已校验的附件写入原会话。
- MCP 服务由独立脚本管理，沿用 ComfyUI 的只读就绪和任务门禁。Hermes 包与 SSH 兼容桥保留为冻结的回退路径。

## 生图插件 0.6.5 · Qwen 编辑 seed 来源保护

- 将当前 Qwen Image 2.1 同源 seed 再编辑的纹理劣化触发条件列为重要使用约束；客户端 edit 默认随机新 seed，文生图仍默认固定0。
- 在现有 SQLite 中登记 Qwen 输出的文件 SHA256 与实际生成 seed。新旧编辑入口共同校验所有参考图与完整批量区间，显式冲突自动替换并披露请求值、实际值及原因。
- 未知来源允许编辑并标记未校验，显式未查到冲突的 seed 保留。来源记录独立于图片/回执清理，升级幂等补录，不建立全局或祖先 seed 黑名单。
- 复用现有文件 SHA256 校验，字节相同的副本和改名文件仍可匹配。SDK / Hermes 包维持 0.7.2、契约协议维持 7，客户端发布契约随插件同步更新。

## 生图插件 0.6.4 · 编辑 auto 跟随参考图 latent

- 修复后台任务把编辑 `size=auto` 改写为原图固定宽高的问题；客户端与 worker 保持 `follow_image`，由服务端编码器在参考图缩放、对齐后确定采样 latent 尺寸。
- 原始参考图不再套用显式输出宽高限制；保留用户明确指定的比例和宽高。fast 的 sigma 分辨率偏移继续使用实际采样 latent，档位、步数和 CFG 不变。
- 更新工具描述、中文文档及跨包回归；Ubuntu SDK / Hermes 包维持 0.7.2、契约协议维持 7，客户端发布契约随插件同步更新。

## 0.7.2 · 桌面会话绑定与回图

- 修复桌面有可信网关路由却被要求 bot 身份的问题；保留原聊天、用户及逻辑会话，不使用共享本地身份覆盖。
- 桌面后台任务先取得核心签发的持久投递目标，再启动 worker；结果经通用完成通知接口写回原会话，独立于 Telegram 连接，不触发模型回复。
- 固定任务创建时的会话；切换窗口、压缩历史与重启不改变目标，原会话删除后取消投递。冻结通知请求并按事件 ID 幂等重放。
- 本地任务、图片引用和标题卡按逻辑会话隔离；通知在筛选路由后限量读取，避免其他会话积压造成饥饿。
- 生图插件更新为 0.6.2，Ubuntu SDK/Hermes 包对齐 0.7.2，契约 7 与现有工具参数保持兼容。

## 0.7.1 · 邮件配置与抄送

- SMTP 支持可选抄送地址，并将其加入实际投递信封；省略时兼容已有配置。
- 新增 `configure-email` 管理命令，在交互终端隐藏输入授权密码，原子写入本机 0600 私密配置，可同时排队测试邮件。
- Ubuntu SDK 与 Hermes 包版本对齐为 0.7.1；插件代码、工具参数与契约 7 保持兼容。

## 0.7.0 · 硬件监控与睡眠恢复

- Ubuntu 增加标准库 CPU/GPU 监控、隔离且单实例的 GPU 探测、持久告警和 SMTP 投递队列。
- 可选 systemd 安装器协调睡眠前停止与唤醒后恢复；活动任务阻止睡眠，恢复失败保留门禁并报警。
- 复用原 ComfyUI 启动脚本、信号退出策略和真实出图验证；状态补充硬件健康与睡眠周期，Hermes 工具参数及契约 7 保持兼容。
- Hermes 包版本随 SDK 更新为 0.7.0；插件运行代码与各自版本不变。
- 提交前复查补齐跨周期迟到任务校验、部分停机门禁保护、GPU 状态缓存读取、内核告警补发和连续恢复计数，以及安装/卸载失败回滚。

## 2026-11-06 · 首次独立仓库整理

版本：Ubuntu SDK 0.6.1 / 生图插件 0.6.1 / 管理插件 0.3.1 / 契约 7。

- 将现有最新源码拆成 `hermes/` 与 `ubuntu/` 两个独立 uv 包，移除临时工作目录和个人部署路径依赖。
- SSH 服务实现与操作 worker 迁入 Ubuntu SDK；客户端保留固定入口与有限后台观察/投递逻辑，不再向服务端传输整套实现。
- 引入显式客户端发布契约文件与导出工具，保留运行时版本/hash 漂移检测。
- 增加成对安装、旧插件备份与失败回滚脚本，不自动改 profile 或重启网关。
- 将 ComfyUI 根目录、原启动脚本和 uv 路径配置化；保护实际配置的脚本与依赖文件。WoL 可选成对配置，在线 SSH 使用不依赖 WoL 参数。
- 保留统一工作流、fast/quality、批次、多图编辑、异步回图、标题卡、任务恢复、安全信号升级、防休眠和数量清理行为。
- 只分发当前工作流快照，移除 UI 默认提示词和私人图片名，保留模型、节点和拓扑；示例只含几何测试图。
- 补齐中文部署、配置、兼容、架构、排障、开发与验证文档。未迁移历史数据，未更改线上部署。
