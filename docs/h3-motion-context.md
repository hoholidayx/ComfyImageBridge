# H3 Omni Motion Context 连续镜头

2026-12-30 · Bridge 0.36.0。新装默认关闭，使用前检查实例的 `video_capabilities`。第 2 节为原型实验，第 7 节为初版验收，第 8 节为尾帧验收。

## 1. 第一版交付目标

Agent 提交首段，取回 MP4 审片，再按选中的父段改提示词、试另一版或继续拍。每段独立排队，段间可插入 ChatR 生图、改图或其他视频任务。即使 Omni 已卸载、ComfyUI 或 Bridge 已重启，仍能从磁盘恢复同一镜头。Agent 只保留任务号和片段关系，无需搬运 latent 或维持会话。

在现有 Omni hybrid adapter 内增加可选续写模式，复用原生 Jobs、共享 GPU 调度、温控、监控、恢复和文件返回。沿用 8 步模型及实测图。普通 Omni、DWD、ChatR 的接口、默认值和执行图保持不变。第一版不引入 Nexus UI、视频工作台、自动导演、多镜头编排、超分、统一配音或音频续写。无需第二套 ComfyUI。

## 2. 已有证据与开发起点

### Windows 实验交接

2026-12-29，RX 7900 XTX 24 GB，ComfyUI 0.50.0，ROCm 10.2。以下节点、图、逐段耗时和观感来自交接，该组数据来自独立实验。

| 项目 | 已有资料 |
|---|---|
| 节点 | [ComfyUI-H3-Motion-Context v1.2.0](https://github.com/NikoDemon80/ComfyUI-H3-Motion-Context/tree/v1.2.0)，固定提交 `e75ffd3981c1df05fc257a338e6011343b65913b` |
| 已安装并运行 | `E:\ComfyUI\runtime\win-amd\ComfyUI\custom_nodes\ComfyUI-H3-Motion-Context` |
| 图和日志 | `E:\ComfyUI\runtime\win-amd\h3-context-test-20261229\` 中的 `clip01.json` 至 `clip04.json`、`run.py`、`state.json` 和各段 history |
| 分段产物 | `E:\ComfyUI\output\h3-context-test-20261229\` 下的原生视频和 latent 子目录内四份 safetensors |
| Mac mini 成片 | `~/Downloads/H3-Motion-Context-Outfit-20s-20261229.mp4` |
| 模型与采样 | `fasth3_omniref_8step_pruned_int8_convrot.safetensors`，Euler / simple，8 步，VSA，沿用正式 VAE 与文本编码器 |

四段均为 480×704、24 fps，context 为 22 帧，开启 Geiru drop，末段设置 `last_clip=true`。

| 片段 | 父段 | 原始采样帧 | Trim 后交付帧 | 交付时长 | 实验耗时 |
|---|---|---:|---:|---:|---:|
| 01 首段 | 无 | 141 | 124 | 5.167 秒 | 123.30 秒 |
| 02 中间段 | 01 | 158 | 119 | 4.958 秒 | 129.28 秒 |
| 03 中间段 | 02 | 158 | 119 | 4.958 秒 | 129.23 秒 |
| 04 末段 | 03 | 141 | 119 | 4.958 秒 | 117.24 秒 |
| 合计 |  | 598 | **481** | **20.042 秒** | **499.05 秒** |

实验记录显示接缝自然、无明显曝光跳变，第二段曾出现杯子重复。Agent 仍需检查人物、物体数量和动作连续性。没有逐段显存数据，不能据此推定其他尺寸或时长的性能。

**离线复核**　Mac mini 成片经 `ffprobe -count_frames` 读出 H.264、yuv420p、480×704、24 fps、481 帧、20.041667 秒，只有视频轨。`ffmpeg -v error -xerror` 全片解码通过。本轮在 Windows 隔离目录复用实验文件，逐段核对四张编译图，忽略提示词、种子、文件路径和目录内的 clip 序号后节点、参数及连线一致。用四份 AV latent 和四段 MP4 离线重建队列、收集结果、拼接及解码，得到 481 帧静音视频。模拟清理已收尾链后仍可取成片。原始资料未改动。没有向 ComfyUI 提交生成，也未复核新生成片段的接缝。普通 Windows Omni 仍按原契约输出有声视频。

## 3. 图与帧数

[Motion 编译器](../src/comfy_workflow_api/workflows/h3_omni/motion/graph.py) 复用版本化 Omni hybrid 快照及多参考编译逻辑，按 v1.2.0 实测图接入以下节点。运行时不依赖实验目录。

1. 首段保留独立身份参考和首帧 guide，Motion Context 不接父 latent。未单独给身份参考时，首帧兼作身份参考。
2. 后续段用 `MiniMaxH3MotionContextLoadLatent` 加载**所选父段**的完整 safetensors，再接 `MiniMaxH3MotionContext`。身份参考可继续使用，起始帧不再接首帧 guide，防止覆盖锁定的上下文。
3. Motion Context 的 conditioning 接 `BasicGuider`，latent 接 `SamplerCustomAdvanced`。保留实测 VSA 配置。H3 Sparse Hold 与 VSA 不兼容，本版不接入。
4. 采样后分两路。一路经 `MiniMaxH3MotionContextSaveLatent` 保存完整 AV latent，包括末段。另一路视频解码后经 `MiniMaxH3MotionContextTrim`，再 `CreateVideo` → `SaveVideo`。检查两路均执行，MP4 成功不能代替 latent 成功。
5. Geiru drop 去掉段尾 17 帧减速区。上表可用首段减 17、中间段减 22 和 17、末段减 22 对账。以实测 Trim 及脚本为准，只裁一次，禁止在续写或拼接时再次扣掉父段尾帧。

请求长度、采样长度、交付长度分开记录。沿用 `duration` 或 `frames` 二选一，省略时以普通 124 帧为请求基准。约 5 秒的四段用上表做首个回归，不能将四段都报成 124 帧。采样遵守 H3 的 `5 + 17k` 网格，资源和 ETA 用原始采样帧数与内部渲染尺寸，回执 `frames` 和 `duration` 用交付帧数与 FPS。受理时标明预计交付，完成后按解码实数确认。

设 B 为请求帧数向上对齐到 `5 + 17k` 的结果。首段采样 `max(39, B + 17)`，中间段采样 `max(90, B + 34)`，末段采样 `max(90, B + 17)`。首段至少要留出 22 帧上下文和 17 帧尾部，续段需满足节点对锁定区间小于半段的要求。短请求可能变长，按回执报告。每段请求仍最多 10 秒或 240 帧，内部采样含上下文。除交接四段外，其他长度只做过离线推算。尺寸与素材沿用 Windows 普通片规则，估时依据普通 Omni 标定数据，仅供参考。

## 4. Agent 接口

### 发现与提交

在 `video_capabilities.models["minimax-h3-omni"]` 下公布 `continuation`，说明启用状态、禁用原因、首段与续段素材、尺寸和时长规则、FPS、上下文、裁剪、音轨及收尾方式。区分已配置与最近一次节点验证状态，查询能力不拉起 ComfyUI。缺能力时不宣称可用。DWD 不支持续写。省略 `continuation` 的请求沿用原路径。

以下调用 `video_submit`。示例 ID 与 PNG 为占位符。首段必须给 `first_frame`，可传最多九张独立身份参考，省略时首帧兼作身份参考。续段省略或留空 `reference_images` 会继承所选父段的有序参考。续段省略尺寸、画幅和首帧。全程不传音视频参考或 `generate_audio`。

**指定本段结尾**。能力表中 `continuation.last_frame` 可用时，在首段、中间段或末段的请求顶层传 `last_frame`（Base64 PNG）。它和独立参考图可同时使用，不占参考图名额，不改变 `<Picture N>` 编号，也不会继承到下一段。只有准备收尾才将 `continuation.last_clip` 设为 true。

Bridge 在 Motion Context 前接入 Omni 的 `MiniMaxH3AddGuide`。非末段的 `frame_idx=-18` 指向 Geiru 裁剪后保留的最后一帧，末段用 `-1`。续段开头由父段的 22 帧上下文决定。尾帧是生成引导，审片时仍应核对落点和接缝。

**开始新链**。保存服务端返回的 `chain_id`、`segment_id` 和 `task_id`。

```json
{
  "request_id": "11111111-1111-4111-8111-111111111111",
  "model": "minimax-h3-omni",
  "prompt": "固定机位，桌上的小机器人缓缓抬起右臂。",
  "first_frame": "<首帧 PNG 的 Base64>",
  "reference_images": ["<身份参考 PNG 的 Base64>"],
  "resolution": "480x704",
  "duration": 5,
  "continuation": {"action": "start"}
}
```

**接续已审片段**。从父段继承模型、尺寸、画幅、FPS 和上下文设置。默认复用链内保存的身份参考，显式给参考图时按顺序记录本段实际使用的参考。不得自动将首帧再次作为 guide 注入。

```json
{
  "request_id": "22222222-2222-4222-8222-222222222222",
  "model": "minimax-h3-omni",
  "prompt": "保持机位，机器人接着挥手两次。",
  "last_frame": "<本段结束画面的 Base64 PNG>",
  "duration": 5,
  "continuation": {
    "action": "extend",
    "chain_id": "<链 ID>",
    "parent_segment_id": "<首段 ID>",
    "last_clip": false
  }
}
```

- **审片**。用 `video_status(task_id)` 查询状态、阶段和下一步。`completed` 后用 `video_result(task_id)` 取得 MP4 元数据与 `download_path`，沿用 `GET /api/v1/jobs/{task_id}/result`。状态与结果均带链、片段、父段 ID 和帧数。交接中的 `job_id` 对应现有 `task_id`，不另造任务号。`request_id` 只用于幂等。
- **网络重试**。丢失回执时用原键、原参数重放，返回相同任务、链和片段。键相同而父段、提示词、时长、素材、末段标志或模型不同，返回 `409 request_conflict`。原生 HTTP 仍用 `Idempotency-Key` 与 `{workflow, input}`，两入口共享命名空间。
- **重拍候选**。用新 `request_id` 和同一父段创建兄弟片段。例如从 A 生成 B、B′，选 B′ 后显式提交 B′ → C。保留 B 及其后代，不靠最新完成时间选父段。这里不启用已有的局部重拍 retake。
- **收尾**。准备拍最后一段时在 `extend` 中设 `last_clip: true`。末段不可作为新的父段。未标末段的路径无法收尾，请先选择合适的父段，另拍末段。

### 最小 finalize 操作

调用 `video_finalize`，传独立的幂等键、链 ID 与所选整条路径，无需 prompt。

```json
{
  "request_id": "33333333-3333-4333-8333-333333333333",
  "chain_id": "<链 ID>",
  "segment_ids": ["<A>", "<B′>", "<C>", "<D 末段>"]
}
```

服务端先验证同链、从根开始、顺序连续、无重复、全部完成、末段位置正确。拒绝跨分支、缺段和乱序。以有序 ID 列表参与幂等，锁定所选路径，返回独立 `task_id`。拼接是本地文件工作，不派发 ComfyUI、不占 GPU、不拉起模型。使用已 Trim 的单段 MP4，校验编码参数、尺寸、像素格式、帧率、时间基和轨道布局。服务端生成 concat 清单，FFmpeg concat demuxer 加 `-c copy`，默认不重编码、不加转场、不补帧。格式不兼容时首版明确失败。

完成前全片解码，核对时间戳单调、总帧数等于所选段实际帧数之和、时长与音轨策略一致。用原 `video_status` / `video_result` 返回完整 MP4 和选段清单。保留片段和候选，失败可恢复，不能把未完成的临时文件当成成片。

## 5. 持久化、恢复与清理

### 每段独立落盘

Bridge 数据目录下的服务端布局如下。客户端只传 ID，不接收或提交本机路径、latent 字节或 ComfyUI 文件名。

```text
motion-chains/<chain_id>/
  segments/<segment_id>/ref-<序号>.png     身份参考从 0 编号
  segments/<segment_id>/manifest.json
  segments/<segment_id>/av.safetensors
  segments/<segment_id>/clip.mp4
  finals/<task_id>/manifest.json
  finals/<task_id>/result.mp4
```

- 原生任务库负责幂等、状态、任务与片段映射。新链、片段 ID 和父子关系与受理记录在同一事务中分配并固定，服务端生成的 ID 不参与首次请求指纹。先查幂等重放，再校验新提交所需的父资源。任务的 `prompt_id`、运行回执和原有 `result.mp4` 取片约定继续支持恢复。
- 每段 `segment_id` 等于该段的 `task_id`。manifest 保存链和父子关系、工作流版本、预期节点提交、提示词、种子、尺寸及时间参数、context 和 drop、参考顺序、AV 与 MP4 摘要。模型、编码器与两份 VAE 按相对文件名、大小和纳秒修改时间核对。改动这些文件会阻止旧链续写。节点版本需部署时核实，运行时仅核对实际图用到的节点端口和权重选项。
- 节点在 ComfyUI 输出目录的 `video/comfy-bridge-motion/<task_id>/` 下读 `parent/clip_00001.safetensors`、写 `latent/clip_00001.safetensors`，每任务独立使用序号 1。父文件保持只读，兄弟候选和并行任务各写独立位置。

- 收集阶段校验 safetensors 可读、包含图要求的 AV 数据且维度相符，MP4 按 Trim 后帧数完整解码。先写临时文件，校验后原子发布，以 manifest 最后落盘作为文件齐备标记，再把任务置为 `completed`。缺一项均不能作为可续写父段。仅返回白名单回执字段，保留现有 MP4 文件校验。

### 调度与故障边界

1. 新提交校验能力、父段归属和状态。派发前重新检查依赖文件、工作流版本、权重、VAE、内部网格和节点兼容性。后续段显式传入冲突的尺寸、首帧 guide 或不支持的素材时明确拒绝。父段不存在、未完成、已过期、文件损坏或版本不兼容时，错误指出具体原因及是否已受理，禁止退回普通首帧生成。
2. 每段为独立原生任务，复用队列容量、派发锁、温控、资源提示、阶段观察和 ComfyUI 按需启动。采样与收集结束按原机制释放资源，不在 Agent 审片期间持有 GPU，不修改空闲卸载策略。已完成片段与模型缓存无关。
3. 重启后先查任务记录、派发回执和已发布 manifest。已完成直接复用。文件齐备但数据库未提交时核验后补登记。已提交的任务按原 `prompt_id` 查队列和 history，能收集则继续收集。无法确认受理时沿用 `unknown` 核实，不按新任务重投。未完成的拼接可从选段清单重新生成临时文件，不触发采样。

### Motion 专用回收机制（首版必做）

完整 AV latent 是跨重启续写所需的唯一状态。按 **整条链** 管理其生命周期，不能随单段完成、GPU 卸载、普通视频到期或文件修改时间删除。复用 Windows 现有每 15 分钟一次的[媒体维护任务](media-retention.md)，新增独立的 Motion 回收逻辑、预览和统计。无需新增系统定时任务。升级时须单独替换维护脚本。

| 对象 | 回收条件 |
| --- | --- |
| ComfyUI 暂存的父 latent 副本、节点输出、拼接临时文件 | 持久副本已校验并登记、执行者已释放且恢复不再需要时，下轮清理。写入中、受理不确定和待恢复的文件保留 |
| 链内 `av.safetensors`、复用的身份参考 | 整链可续写期间保留全部祖先、兄弟候选及其后代。只有成功收尾或整链明确过期，且不存在使用者时才回收 |
| 各候选的 `clip.mp4` | 仍可被选段拼接时必须保留。解除链路依赖后，仍须满足该段自完成起 7 天的下载期和在途取片保护 |
| 最终 `result.mp4` | 与 latent 分开回收，从成片完成起独立保留 7 天。回收 latent 不得提前删除成片或中断下载 |
| 账本与 manifest | MP4 到期时一起回收对应 manifest。原生任务库保留幂等键、父子关系、选段清单和过期状态 |

**整链结束条件。** `last_clip=true` 只控制该候选的裁剪。仅当 Agent 选定路径的 finalize 已完成全片验证、原子发布并登记成功，才关闭续写并允许回收 latent。拼接失败、取消单段或仅下载审片都不关闭链。收尾与新续写按链互斥，已有未决候选时先等其收束。重复 finalize 用原键返回已有成片或过期状态，无需重读 latent。

**未收尾链的空闲期。** 默认连续 7 天无有效活动后过期，配置值在创建链时固定。以最近一次新任务受理或生成、拼接尝试结束的时间起算，长时间排队或运行不消耗审片窗口。轮询、下载、幂等重放与无效请求不续期。状态回执返回 `chain_state` 和 `continuation_expires_at`（Unix 秒）。未决任务期间暂停到期。不要按某一段的文件年龄推断整链过期。

**回收与恢复顺序**

1. 维护脚本按 `motion_chains` 和 `motion_members` 查找归属，普通视频清理跳过独立工作流 `h3-omni-motion-v1`。先升级独立安装的 Windows 维护脚本，再开放续写。
2. 任务受理与依赖登记共用事务。回收时在写事务中重查链状态、成员、下载占用及 manifest。跳过未决任务，保留可续写链的全部成功候选。仅成功收尾或空闲过期才释放整链依赖。
3. 先提交过期状态，再按固定文件名删除。文件占用或中断时下次继续。任务保留幂等记录，区分链过期和单片过期。不能按扩展名扫描模型或实验目录。
4. 预览和执行共用判定，输出 `motion_staging`、`motion_latent`、`motion_segment`、`motion_final` 及各自的 `_bytes`、受保护链数和错误。遇磁盘不足先处理可回收文件，保留活跃链，按任务号核查收集状态。

## 6. 实现与启用

- [Motion 模块](../src/comfy_workflow_api/workflows/h3_omni/motion/) 负责图编译、父段检查、落盘、收尾和任务映射。[原生 Jobs](../src/comfy_workflow_api/gateway/native/jobs.py) 统一处理幂等、派发、恢复及取片。拼接在独立本地线程中串行执行，沿用任务状态和队列容量。
- [Windows 配置](configuration.md#h3-motion-context) 需已启用 Omni 和实测资源表，配置输出目录、权重根目录和 FFmpeg。启用前按[部署说明](../windows/README.md#h3-motion-context)核对节点和[清理脚本](media-retention.md)。不需要新增服务。
- [MCP](mcp.md#视频工具)、[原生 HTTP](native-jobs.md#h3-motion-context) 和[视频 Skill](../skills/comfy-video-mcp/SKILL.md) 共用模型和任务状态。本轮不扩展 Pi、Toonflow。

## 7. 验收清单

### 离线验收

[专项测试](../tests/h3_omni/test_motion.py) 使用合成图、AV 文件和 FFmpeg 视频。已覆盖默认四段与时长边界、错误父段和权重、父段排队后损坏、候选选路、重建队列、manifest 已写入时恢复、跨 HTTP/MCP 幂等、拼接失败与重试、下载保护、空闲到期和重复清理。四段 Windows 原件回放见第 2 节。

2026-12-29 离线结果共 524 项通过，另有 2 项 Linux 专用测试跳过。通用套件在 Mac 通过 492 项，Windows 套件在目标机隔离解释器中通过全部 32 项。12 组图片执行图与基线一致。Windows 回放还逐字节核对了三个父段副本，验证下载占用期间不回收、释放后可回收。离线 wheel 包含全部 Motion 模块。

尚未模拟真实断电、磁盘写满或 Windows 文件占用下的强制中断。

### Windows 实机验收（2026-12-29）

候选 Bridge 使用隔离账本和同一个 Windows ComfyUI，通过 HTTP MCP 生成仓库几何机器人连续镜头。核对已安装节点的 Python 源码与 v1.2.0 固定提交的归档一致。各段 480×704、24 fps。耗时为 Bridge 状态回执中的秒数。显存按 Windows GPU Adapter Memory 每秒采样，单位 GiB。首段前约 14 秒未采样，表中为观测峰值。

| 段 | 父段 | 采样 → 交付帧 | 排队 | 执行 | 总耗时 | 专用峰值 | 共享峰值 |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: |
| A | 无 | 141 → 124 | 1.72 | 111.71 | 113.43 | 23.09 | 0.44 |
| B | A | 158 → 119 | 0.70 | 119.97 | 120.67 | 23.16 | 0.58 |
| B′ | A | 158 → 119 | 0.85 | 118.72 | 119.57 | 23.22 | 0.62 |
| C | B′ | 158 → 119 | 1.14 | 123.10 | 124.24 | 23.19 | 0.45 |
| D 末段 | C | 141 → 119 | 1.22 | 106.61 | 107.83 | 23.21 | 0.44 |

- 首段后主动卸载模型，可用显存从 2.89 回升到 23.36 GiB。插入 ChatR 快速文生图，512×512 PNG 在 9.80 秒完成。重新加载 Omni 后从 A 分别生成 B 和 B′。每次续写都核对实际执行图的 Load 节点、输入文件与选定父段的 AV latent，确认没有第二次首帧引导。
- 回收前三段的暂存副本，确认候选、参考和 latent 完整，再重启候选 Bridge 和 ComfyUI。新 ComfyUI 无历史任务，原请求重放返回原任务号，C 仍能读取 B′。不存在的父段、错误链 ID、冲突尺寸、DWD 续写及重复首帧均被拒绝。原键修改提示词返回冲突。权重变更和文件损坏用离线夹具覆盖。
- A → B → C → D 返回 `invalid_segment_path`。A → B′ → C → D 收尾耗时 1.09 秒，481 帧、20.041667 秒、无音轨。完整解码后逐帧比对，像素与四段依序解码的结果一致。第 124、243、362 帧后的平均灰度变化分别为 0.72、1.06、1.33（0–255）。抽帧检查未见明显曝光跳变或主体替换。末段内部机器人有缩小、镜头拉远的现象，固定机位仍需审片。
- 收尾后验证原键可重放、新续写被拒绝。预览与执行一致，回收全部 5 份 AV latent 和 5 份身份参考，共 28,845,714 字节。再次取回五段和完整视频，六个文件均与原摘要一致。
- 同一台 ComfyUI 回归普通 Omni 与 DWD。分别用时 54.77 秒和 44.27 秒，均交付 486×864、56 帧、24 fps、32 kHz 立体声，音视频全流解码通过。ChatR v0.2 与原版 Qwen Image 的 fast、quality 文生图与单图编辑共 8 项通过，核对 PNG、实际权重、采样参数、LoRA 支路和参考图数。

## 8. 0.36.0 Windows 尾帧验收

2026-12-30 在 RX 7900 XTX 上使用隔离的回环 Bridge、现有 ComfyUI 和 Pi 视频插件 0.6.1 的本地建单、素材快照、MCP 调用及下载代码。每段请求 3 秒，640×480、24 fps、静音，使用合成的蓝球和桌面。测试按蓝色区域包围框中心测量横坐标。耗时为 Bridge 排队加执行。

| 段 | 素材 | 采样 → 交付帧 | 尾帧索引 | 目标 → 实际 x | 耗时 |
| --- | --- | --- | --- | --- | ---: |
| 首段 | 首帧兼参考图，另给尾帧 | 90 → 73 | -18 | 260 → 260 | 67.14 秒 |
| 中间段 | 继承参考图，另给尾帧 | 107 → 68 | -18 | 500 → 500 | 78.40 秒 |
| 末段 | 替换参考图并给尾帧 | 90 → 68 | -1 | 160 → 160 | 67.14 秒 |

ComfyUI 历史确认两次续拍都加载父段 latent，均未重复引导首帧。两处接缝的相邻帧中心分别从 260 到 263、从 500 到 502。合片用时 1.28 秒，H.264 单流、209 帧、8.708 秒。FFmpeg 全流解码后逐帧 RGB 与分段顺序拼接完全一致。WDDM 采样观察到专用显存最高 23.12 GiB、共享 0.32 GiB，首段采样未覆盖开头。这次验证了几何目标的落点，人物、复杂动作和极短段的画面效果不在实测范围。

另核对了首段仅参考图、参考图加尾帧两种无首帧的图。省去首帧引导后可通过编译与 Windows 在用节点的参数检查，未做这两种起拍的真实推理。当前接口仍要求首段有首帧。原生 AddGuide 还支持指定中间帧位置，当前工具只提供首尾帧。保留续段开头的保护，落在锁定区间内的引导会被节点丢弃。
