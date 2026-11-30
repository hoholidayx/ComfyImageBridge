# 执行流程与数据流

## 网关与工作流模块

Ubuntu 上的 `server.py` 组装一个 HTTP 应用。原生任务接口和 MCP 共享 Bridge worker。原生任务由 `gateway/jobs.py` 持久受理，Qwen 历史任务和 seed 来源继续由原 `ImageJobs` 数据表管理。先保存任务再派发。ComfyUI 的 `/prompt` 负责执行队列，Bridge 的 SQLite 保存调用方的受理和恢复信息。

`workflows/qwen_uni` 持有 UNI 编译器、SDK 执行流程、采样与快照处理。现有 `ubuntu/workflows/` 为 Qwen UNI 专用快照目录，原 SDK 导入保持可用。`workflows/h3_omni` 持有版本化 hybrid API 图、编译器、runner 和 MP4 校验。原生任务注册表通过工作流 ID 选择 runner。H3 子进程从同一已安装包启动，持有 GPU 准入锁与自己的任务锁。温控规则由 `operations/thermal_guard.py` 提供。

Bridge 先核对已派发任务，再按收单顺序处理等待项。Omni 排到前面后等待既有 Comfy 队列清空。Qwen 提交使用同一把 GPU 锁，Omni 的子进程持续持锁到执行结束。子进程写入原 prompt ID 后只提交一次。丢失回执时根据该 ID 查询，缺少证据时保留未知状态。

原生接口接入客户端见[任务接口](native-jobs.md)。Asset Studio 已从 Bridge 构建和运行依赖中移除。

## 内网 MCP

自研框架调用 `image_submit` 后保存任务 ID，由后台客户端查询状态和取回 PNG。服务端的 MCP 适配层只处理协议和输入输出转换，持久任务和 seed 来源由独立生图模块管理。实际出图复用 `WorkflowAPI` 和本机快照。ComfyUI 运维从独立入口进行，生图用例仅消费只读就绪状态。

框架把 PNG 写入会话附件，再以原会话 ID 和任务 ID 写入完成记录。模型侧只看到简短回执和附件引用。断线或切换会话时，投递仍使用提交时保存的会话 ID。工具契约见 [MCP 接入](mcp.md)。

## 生图与 Ubuntu 运维的边界

| 谁负责 | 代码 | 职责 |
| --- | --- | --- |
| Bridge 服务 | `server.py` | 组装 HTTP 路由和健康检查，管理共享 worker 和定时清理 |
| 生图协议适配 | `mcp_server.py`、`openai_images.py` | 校验协议输入并将共享任务结果转换为 MCP 或 OpenAI Images 响应 |
| 生图任务 | `image_jobs.py`、`generation.py`、`seed_policy.py` | 请求去重、持久化队列、编辑 seed 分配、编译、单次提交、进度核对和 PNG 回收 |
| 共享工作流 | `snapshots.py`、`compiler.py`、`client.py` | 校验 uni 快照、生成执行图、访问 ComfyUI HTTP 接口，供用户任务和运维烟测共同使用 |
| 运行时适配 | `backend.py` 的 `GenerationRuntime`、`operations/runtime.py` | 为任务提供就绪判断、提交保护、取图保护和实例退役证据 |
| Ubuntu 运维 | `scripts/comfyui-service.py`、`operations/`、`sleep_guard.py`、`sleep_cycle.py` | 管理进程、执行诊断出图、核验实例归属、协调睡眠、轮转日志和清理退役记录 |

MCP 接单时先检查就绪。worker 即将提交时，在准入锁内重新核对当前实例的就绪凭据，再登记在途任务。管理操作会检查这份登记，避免在提交途中停止进程。接单检查失败时，提交工具直接返回 `backend_unavailable`。任务入队后检查失败时，worker 将同一错误码写入任务状态。服务启动和恢复由运维入口执行。

Ubuntu 的 `operations/sleep_policy.py` 负责识别当前定时休眠，`operations/sleep_inhibitor.py` 负责对应的系统锁。只有确认策略已启用的请求才登记防休眠 lease。MCP 任务队列独立于桌面会话和系统电源接口。

运维烟测直接读取经校验的快照，使用独立的 prompt ID、输出目录和回执。就绪凭据绑定实例、恢复纪元、启动脚本以及构建和验证诊断图所需的代码与工作流清单。修改邮件或日志轮转代码可沿用现有凭据。

任务取图时的清理在结果保护锁内进行。Bridge 服务将周期清理绑定到持有单实例锁的 worker，服务退出时会等待清理线程结束。完整清理协调任务保留、批次回收、退役回执和日志轮转。

## OpenAI Images 兼容入口

启用 `openai_images.enabled` 后，`server.py` 注册模型列表、文生图和编辑路由。兼容层复用 MCP 的 `ImageJobs`、SQLite、队列上限和 worker，在 HTTP 请求内有界等待 PNG。文生图和编辑的 HTTP 请求合计最多两个，为 MCP 提交和查询留出处理容量。HTTP 超时和断线后，已受理任务继续执行。相同幂等键和输入可用来续等或取回原结果。[OpenAI Images 接入](openai-images.md)

## 参数与快照

文生图和编辑两个别名共用一份 uni 文件。编译器按参考图数量连接图像入口。两个档位均使用原图的 KSampler、Euler/simple、CFG 1 和空负向提示词。默认 quality 关闭加速 LoRA，运行 40 步。fast 打开加速 LoRA，运行 6 步。

编辑 `size=auto` 从客户端任务到后台 worker 始终保持 `follow_image`，由服务端编码器按第一张参考图处理后的尺寸提供采样 latent。客户端不把原始 PNG 的宽高改写为显式输出尺寸。明确指定的比例或宽高使用独立尺寸分支。

快照显式同步，不跟随 UI 的临时更改。任务记录快照 hash、拓扑 hash 和后端版本。快照默认提示词与图片名在分发时改为几何示例，执行时仍使用本次请求的参数。同步新拓扑后必须先校验支持范围，不应通过关闭校验硬跑。

## 任务与结果

生图队列用 SQLite 持久化请求 ID、请求指纹、任务状态及已验证的 PNG。执行图和工作流回执由 SDK 保存在 Ubuntu 的任务目录。提交超时后沿用原 ID 查询。任务模块固定对应 SDK 结果以便异常退出后恢复，完成事务后才释放固定标记。

每个新 UNI edit 在公共预览或提交准备时只分配一次随机 seed，覆盖合法的调用者固定值；底层图编译保持确定性，状态、历史和结果查询不重新分配。预览不为后续提交预留 seed，文生图固定 seed 不变。MCP 另按参考图 SHA-256 查询已知生成 seed 作为排除项，提交前把实际值写入日志。批次按子任务记录实际 seed，编辑批次不存在单个父 seed。图片过期后保留轻量来源和请求指纹。保留范围和日志轮转见 [Ubuntu 运维说明](../ubuntu/README.md#产物防睡眠与清理)。
