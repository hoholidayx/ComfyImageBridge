# 执行流程与数据流

## 网关与工作流模块

公共包位于根目录 `src/comfy_workflow_api/`。Windows 通过 `platforms/windows_gateway.py` 装配 HTTP 服务，图片与视频共用进程内派发器。平台适配负责服务路径、进程识别、凭据访问、GPU 资源观察、视频 worker 和参考图编码节点。Windows 使用持锁线程运行 H3，调用本机 ffprobe 验收，不加载 Linux 运维模块。下文的独立进程、温控与睡眠门禁属于 Linux 部署。

Ubuntu 的 Bridge HTTP 应用与每个 stdio 子进程分别装配协议。HTTP MCP 和 stdio 共用同一份 MCP Server 定义。两者与 OpenAI Images 通过 `workflows/image_jobs/` 访问同一 SQLite 队列，H3 原生任务由 `gateway/native/` 受理。独立的 `gateway/worker.py` 持有数据目录的 worker 锁，恢复任务、协调两套队列并向 ComfyUI 的 `/prompt` 提交执行图。

`workflows/image_jobs/` 保存公共请求、幂等指纹和 PNG。`workflows/image_runs.py` 负责提交、续查和取图，按模型选择 `workflows/qwen_uni/` 的 UNI 编译器或 `workflows/h3_image/` 的静态图、编码预算和本机节点校验。执行器从已保存的有效请求提供实际 seed。生图队列在提交前记录 prompt ID、固定结果，并用原 ID 续查。Qwen 快照位于 `workflows/`。

`workflows/h3_omni/` 管理有序输入、版本化执行图、runner 与 MP4 校验。原生任务按工作流 ID 选择 runner，网关将工作流拒绝原因转换为 HTTP 错误。H3 新任务在幂等查询之后、完整 PNG 解码之前检查总像素。带参考视频时，入队前用现有 ComfyUI Python 环境的 PyAV 检查 MP4。派发时检查本机节点能力，并将素材按内容哈希上传至任务目录。H3 子进程继承提交锁和任务锁，任务运行时每秒记录用于资源摘要的显存和可用内存。

`gateway/dispatch.py` 先核对两套队列中已派发的任务，再按收单顺序选择下一项，时间相同时原生任务优先。图片和视频都进入 ComfyUI 自己的队列。H3 Omni 子进程持有排他提交锁，单次 `/prompt` 请求结束后释放该锁，并持有自己的任务锁直到收尾。丢失回执时根据原 prompt ID 查询，缺少证据时保留未知状态。

原生接口接入客户端见[任务接口](native-jobs.md)。Asset Studio 已从 Bridge 构建和运行依赖中移除。

## 内网 MCP

自研框架调用 `image_submit` 后保存任务 ID，由后台客户端查询状态和取回 PNG。`image_generate` 复用相同的受理和取图流程，在单次调用内有界等待，并限制同时等待的请求数。MCP 连接说明公布已启用的图片模型并指明 H3 Omni 原生接口路径。MCP 适配层处理协议和输入输出转换，持久任务和 seed 来源由独立生图模块管理。实际出图复用 `WorkflowAPI` 和本机快照。ComfyUI 运维从独立入口进行，生图用例消费只读就绪状态。

框架把 PNG 写入会话附件，再以原会话 ID 和任务 ID 写入完成记录。模型侧只看到简短回执和附件引用。断线或切换会话时，投递仍使用提交时保存的会话 ID。工具契约见 [MCP 接入](mcp.md)。

## 任务观测

图片、语音和视频的查询共享 `task_status/`。适配器把后端事件映射成带时间的 `Observation`，估时策略从当前步速或已验证产物的耗时取样，查询视图合并任务生命周期、观测和队列快照。三种任务分别在自己的 SQLite 库增加观测表和有界样本表，前端取得任务记录后读取本地数据。[状态字段与估时策略](task-status.md)

独立 worker 使用自己的 ComfyUI WebSocket 客户端 ID。图片派发和视频子进程在原单次 POST 前登记 prompt、服务实例和由执行图得到的节点阶段。连接只处理登记的任务，阶段变化立即落盘，同节点计数合并写入。断线后轮询队列和历史继续推进任务。CPU 执行器独立确认子进程正在工作。云端适配器可将回调或遵守供应商再查间隔的轮询结果映射为相同观测，同步请求可映射为 `waiting_provider`。

## 生图与 Ubuntu 运维的边界

| 谁负责 | 代码 | 职责 |
| --- | --- | --- |
| Bridge 服务 | `gateway/` | 组装协议、管理 worker，协调原生任务与生图任务 |
| 生图任务 | `workflows/image_jobs/`、`workflows/image_runs.py` | 共享队列、SQLite、单次提交、续查与 PNG 回收 |
| 图片模型 | `workflows/qwen_uni/`、`workflows/h3_image/` | 各模型的画布、参考图和采样执行图 |
| H3 工作流 | `workflows/h3_omni/` | 有序素材、执行图、单次提交和 MP4 验证 |
| 运行时适配 | `backend.py` 的 `GenerationRuntime`、`operations/runtime.py` | 为任务提供就绪判断、提交保护、取图保护和实例退役证据 |
| Ubuntu 运维 | `operations/` 的 `bridge/`、`comfyui/`、`power/`、`hardware/` 和 `maintenance/` | Bridge 与 ComfyUI 启停、睡眠门禁、硬件告警和周期维护 |

共享 worker 承载环境观测。按需启动、人工启停和睡眠恢复调用同一个 ComfyUI Monitor。提交时在准入锁内核对当前实例的就绪凭据，登记在途请求与 prompt 后单次提交。占用探测读取目标卡利用率和进程证据。占用快照随 worker、服务实例或睡眠周期变化失效。确认的外部活动经任务层传到调用入口。持有独立锁的任务期温控守护覆盖图片、视频和烟测，按当前实例和恢复纪元查证已登记任务后再定向取消。温控采样只读取热点和风扇 PWM，循环覆盖最新快照。[环境监控与按需启动](../ubuntu/README.md#共享-worker-环境监控与按需启动) · [任务温控](../ubuntu/README.md#任务温控)

`operations/power/gate.py` 管理睡眠门禁和恢复授权。提交、服务管理和 inhibitor 使用同一个准入锁。睡眠协调器经 Monitor 调用 ComfyUI 管理器，故障通过硬件事件库进入邮件队列。监控采样与 SMTP 发送分别运行。只有确认策略已启用的请求才登记防休眠 lease。

运维烟测读取并校验当前快照，使用独立的 prompt ID、输出目录和回执。就绪检查读取当前进程与监听归属、恢复纪元、成功烟测及后续失效记录。旧回执仍可读取，新回执省去源码指纹。受保护的 ComfyUI 启动脚本和依赖文件仍在启动前后核对。

任务取图时的清理在结果保护锁内进行。持有单实例锁的 worker 负责周期清理，停止 worker 时会等待清理线程结束。完整清理协调任务保留、批次回收、退役回执和日志轮转。

## OpenAI Images 兼容入口

启用 `openai_images.enabled` 后，网关注册模型列表、文生图和编辑路由。兼容层复用 MCP 的 `ImageJobs`、SQLite、队列上限和 worker，在 HTTP 请求内有界等待 PNG。文生图和编辑的 HTTP 请求合计最多两个，为 MCP 提交和查询留出处理容量。HTTP 超时和断线后，已受理任务继续执行。相同幂等键和输入可用来续等或取回原结果。[OpenAI Images 接入](openai-images.md)

## 参数与快照

Qwen 两个别名依受理档位选择独立校验的 ChatR 90K 或原版 UNI 快照。默认 chatr 使用位置型 ModelSamplingFlux、8 步 LoRA。显式 fast 和 quality 沿用原版 6 步和 40 步。[兼容规则](configuration.md#uni-默认模型与回退)

Qwen 编辑 `size=auto` 从客户端任务到后台 worker 始终保持 `follow_image`，由服务端编码器按第一张参考图处理后的尺寸提供采样 latent。客户端不把原始 PNG 的宽高改写为显式输出尺寸。明确指定的比例或宽高使用独立尺寸分支。

快照显式同步，不跟随 UI 的临时更改。任务记录快照 hash、拓扑 hash 和后端版本。快照默认提示词与图片名在分发时改为几何示例，执行时仍使用本次请求的参数。同步新拓扑后必须先校验支持范围，不应通过关闭校验硬跑。

## 任务与结果

生图队列用 SQLite 持久化请求 ID、请求指纹、任务状态及已验证的 PNG。执行图和工作流回执由 SDK 保存在 Ubuntu 的任务目录。提交超时后沿用原 ID 查询。任务模块固定对应 SDK 结果以便异常退出后恢复，完成事务后才释放固定标记。

每个新 UNI edit 在公共预览或提交准备时只分配一次随机 seed，覆盖合法的调用者固定值；底层图编译保持确定性，状态、历史和结果查询不重新分配。预览不为后续提交预留 seed，文生图固定 seed 不变。MCP 另按参考图 SHA-256 查询已知生成 seed 作为排除项，提交前把实际值写入日志。批次按子任务记录实际 seed，编辑批次不存在单个父 seed。图片过期后保留轻量来源和请求指纹。保留范围和日志轮转见 [Ubuntu 运维说明](../ubuntu/README.md#产物防睡眠与清理)。
