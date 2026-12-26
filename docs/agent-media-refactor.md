# Agent 直连 ComfyBridge 与 Pi 视频插件重构方案

2026-12-26 · 设计稿 · 基线为 ComfyImageBridge 0.28.0（`e2ac00d`）。下文的新增工具、字段和验收项用于指导开发。当前可调用的接口以 [MCP 文档](mcp.md) 和实例的 `tools/list` 为准。

## 实施进度

截至 2026-12-26，Bridge 接口基线已更新到 0.30.0。第二阶段的 [pi-video-generation 0.1.0](https://github.com/hoholidayx/pi-video-generation/tree/fcf134fb18e9c1b20d07c20f3f8ccec5a2f17c01) 位于同级独立仓库 `pi/pi_extensions/pi-video-generation/`，配置、调用示例和复核命令见该仓库的 `README.md`。仅启用插件的 Pi 会话注册 `video_generate`、`media_status` 和随包 Skill。

已在隔离 Pi 1.8.0 用户目录用模拟 Bridge 测试首尾帧、独立参考图、同步与异步取片、跨进程恢复、分支隔离及图片插件共存。当前 `media_status` 可查询本插件的视频任务。

2026-12-26 已用隔离 Pi 在 Windows 正式 Bridge 0.30.0 完成四条出片，包含 DWD 单首帧、双帧静音、Omni 纯参考，以及 ChatR 图片原件接 DWD 竖屏样片。四条均完整解码，124 帧、24 fps，音轨有无与请求一致。首条是脚本基线，其余三条由 Pi CC Switch 配置的 Mac Studio `qwen4-35b-a3b` 发起，实测思考级别 `high`，另有两个不受理的边界用例。详见插件 README 的实机记录。图片侧任务摘要事件、全量强弱模型对照、Orca 桌面与手机验收仍待完成。

2026-12-26 已推送插件并在 Pi 按完整提交固定安装，当前只启用 Novia视频制作员。使用已安装包和正式配置在目标 Bot 目录启动独立 Pi RPC，核对两个工具与随包 Skill 各注册一次。图片制作员、Novia 和普通项目均未注册视频工具或视频 Skill。Windows Bridge 保持 0.30.0。

## 目标与交付

用户说“用刚才那张图做一个竖屏视频”时，Pi Agent 从当前会话选取原图，调用一次 `video_generate`。插件立即返回可续查的任务号，稍后在原会话交付可打开的 MP4。模型只决定素材角色、提示词和用户指定的选项。日常任务直接连接 Bridge，涉及画布、节点编排和项目协作时使用 Toonflow。

**本轮确定新增独立 Pi 插件 `pi-video-generation`**，与 `pi-image-generation` 同级，独立建仓、安装、配置、测试和发布。建议工作树如下。

```text
pi/pi_extensions/
├── pi-image-generation/
└── pi-video-generation/
```

| 交付位置 | 本轮职责 |
| --- | --- |
| ComfyImageBridge | 优化 MCP 能力发现、默认值、错误和执行回执。继续由已有工作流、原生 Jobs 和共享 GPU 队列完成生成、恢复和媒体校验。 |
| pi-video-generation | 注册视频工具，负责本机文件、Bridge 地址、任务持久化、断线恢复、MP4 下载与会话交付。首版覆盖 Windows H3 普通视频。 |
| pi-image-generation | 延用已发布的生图、编辑及后端选择规则。补充 PoseStudio 实际生效反馈和可供查询的图片任务摘要。 |
| 文档与 Skill | 分开描述 Pi 工具和 Bridge 原始 MCP 调用，提供弱模型可以直接套用的最小示例。 |

两个插件共享同一 Bridge 实例。复用 MCP 传输、PNG 处理和轮询的通用实现时，取两侧实际使用的最小接口，独立测试和版本化。安装任一插件都能单独工作，运行时无需另一个插件的源码目录。服务端继续使用现有端口和任务库。Toonflow 通过既有原生 HTTP 契约访问同一批模型。

## 1. 先修复弱模型容易踩到的协议问题

下表来自 0.28.0 离线 MCP 客户端复现和源码核对。每行同时是相应改动的回归用例。

| 场景 | 当前表现 | 目标行为 |
| --- | --- | --- |
| 客户端将 Schema 默认值填回请求 | 默认 Omni 加 `generate_audio: true` 被拒，错误提示缺帧 | 从通用 Schema 移除该字段的全局默认值。DWD 仍默认有声。已保证有声的 Omni 普通路线兼容显式 `true`，规范化成省略。对不支持的静音或无法保证的音轨要求，点明字段和能力。 |
| DWD 首帧加 `reference_images: []` | 提示需要首帧或尾帧 | MCP 路由前统一移除三个空参考数组。DWD 收到非空独立参考素材时指明冲突字段，保留用户选择。 |
| Windows 普通视频填 `target_frames: 124` | 误入未启用的重拍路线 | 当前部署未启用重拍时隐藏 `mode`、`target_frames`。普通片默认 124 帧、24 fps，0.31.0 起用 `duration` 或 `frames`。 |
| 按全局指令用视频 `request_id` 查进度 | 返回 `task_not_found` | 分媒体说明两种 ID 语义。视频提交工具明确指示保存返回的 `task_id`。 |
| 将 Toonflow 的 `generateAudio` 用于 MCP，或图片 `seed` 传数字 | 只返回通用 Schema 错误 | 保留 `invalid_request`，指出字段、期望类型和修正示例。图片种子是十进制字符串。 |
| 图片和视频都传 `700x700` | 图片报对齐错误，视频可通过预算校验 | 图片 `size` 写明每边 64–2048 且为 32 的倍数，给出有效示例。视频 `resolution` 独立解释成片尺寸与内部网格。 |
| 以三张图显式请求 PoseStudio | 普通编辑受理，状态无法确认旁路 | 在状态和结果中明确是否采用姿态控制及原因。普通编辑保留所有素材和顺序。 |

### MCP 改动落点

- [工具注册与说明](../src/comfy_workflow_api/gateway/protocols/mcp.py)按当前实例生成 Server Instructions、输入提示和默认值。说明在图片工具内 `request_id` 同时是 `task_id`。仅启用的图片模型出现在选项和档位提示中。
- [视频工具](../src/comfy_workflow_api/gateway/protocols/mcp_video.py)新增只读 `video_capabilities`，直接返回 [VideoModels.capabilities()](../src/comfy_workflow_api/gateway/native/video.py) 的数据。与 `GET /api/v1/video/capabilities` 比较同实例结果。客户端连接旧版时，仅在缺少该工具时改用已有 HTTP 能力接口。认证或连接失败要报告实际原因。
- 视频 Schema 按所有已启用模式的能力并集生成。独立参考图、音视频参考、重拍、静音选项仅在有对应能力时公布。重拍可独立使用音视频字段。按模型写清必需素材和互斥项，服务端校验实际组合。保留只有 DWD 时显式选择模型的规则。
- 给 `video_status` 补充与真实回执一致的 `outputSchema`，复用 [状态结构](../src/comfy_workflow_api/gateway/protocols/mcp_status.py)。区分受理、进度和取片元数据。保留 `structuredContent`、原错误码和资源超限的 `details.limits`、`details.suggested_resolution`。校验错误按字段返回可执行的修正，不回显媒体内容。
- [图片任务](../src/comfy_workflow_api/workflows/image_jobs/service.py)对显式请求姿态控制的任务记录适配判断。受理时说明是否支持，执行后依据实际执行分支给出 `pose_control_applied` 和旁路原因。执行前、失败及缺少证据的历史任务允许缺省。保留已有指纹和重放语义。仅 ChatR Omni v0.2 双参考、fast 或 quality 可启用。已知姿态深度图用于控姿时必须显式传 `pose_control: true`，图片数量只参与兼容性判断。

新增能力由旧客户端可忽略的字段或工具提供。原生 HTTP 的工作流 ID 和历史结果继续可用。可信局域网内统一按 Bridge 地址访问，无需凭据。图片和视频可按原任务 ID 跨连接取件，视频请求键全实例共享。先在 MCP 边界规范化兼容输入，再使用既有路由、校验和幂等逻辑。

## 2. Pi 给 Agent 的工具

以下为建议首版契约。Pi 管理素材与任务时，日常 Agent 只看到业务工具。原始 MCP 的同名图片工具留给直接接入的客户端，避免同一 Bot 出现两套 `image_generate` 参数。

| Pi 工具 | 注册方 | 目的 |
| --- | --- | --- |
| `image_generate` | 图片插件 | 文生图。沿用必填 `description`、`prompt` 和现有后端规则。 |
| `image_edit` | 图片插件 | 本机有序参考图编辑。额外必填 `images`，按需使用 `pose_control`。 |
| `video_generate` | 视频插件 | 生成一条 MP4。按素材字段选工作流，按 `model` 选模型。 |
| `media_status` | 建议由视频插件统一注册 | 用户追问进度或找回成品时，传本地 `task_id`。常规提交后由后台跟踪。 |

图片插件独立安装时沿用已有回图方式。两插件共存时，建议通过 Pi 进程内事件按任务归属查询图片摘要，视频插件查询自己的记录。每个插件自行校验会话与分支，避免跨库读取和工具重名。查询已完成任务返回现有文件引用，重复查询只读。模型上下文中保留标题、任务号和可复用原件路径。

### `video_generate` 参数

| 字段 | 类型与默认值 | 给 Agent 的说明 |
| --- | --- | --- |
| `prompt` | 必填字符串，1–8000 字符 | 写动作、镜头、场景及需要的声音。使用独立参考图时用 `<Picture 1>` 等编号。 |
| `description` | 可选短标题 | 供用户辨认成片。省略时由插件按任务号生成短标题。 |
| `model` | 可选枚举，跟随实例默认值 | Windows 默认 `minimax-h3-omni`，8 步。用户指定 DWD 或两步路线时选 `minimax-h3-dwd`。实例无默认模型时要求明确选择。 |
| `first_frame`、`last_frame` | 各一个可选文件引用 | 首帧、尾帧可单用或合用。DWD 至少需要其中一个。 |
| `reference_images` | 可选有序文件引用数组 | Omni 独立参考图，可单独或与首尾帧混用，最多 9 张，合计最多 11 张。 |
| `aspect_ratio` | 可选比例，如 `9:16`、`4:3` | 仅指定画幅时使用，按该画幅试跑约 480p。 |
| `resolution` | 可选宽高，如 `576x1024` | 用户明确要求尺寸或升格时使用。与画幅同时提供时宽高优先。 |
| `generate_audio` | 可选布尔 | 普通视频默认有声。DWD 需要静音时传 `false`。Omni 当前只交付有声普通视频。 |
| `async` | 可选布尔，默认 `true` | 默认后台完成并推送到原会话。当前轮必须拿到文件时用 `false`。 |

至少提供一份有效画面素材。普通 Omni 的独立参考图按数组从 1 编号，首尾帧占各自的引导槽。只有引导帧时，Omni 的首帧兼作 `<Picture 1>`，仅尾帧时由尾帧承担。DWD 使用独立帧引导语义。请求不兼容时保留模型、槽位和全部素材，解释冲突，等待调用方修改。

文件引用支持插件所在主机的绝对路径、图片插件返回的原图链接及宿主可解析的附件引用。先解析为本机文件，再将静态 PNG、JPEG、WebP 转为有序 PNG 快照。文字输入中无需 Base64、凭据、远程路径、工作流 ID、步数或 CFG。

### 最小调用示例

从图片插件的原图生成竖屏样片，使用默认 Omni。

```json
{
  "prompt": "蓝色小机器人抬手挥动，镜头缓慢推进，能听见轻微的机械声。",
  "first_frame": "/Users/demo/Pictures/robot.png",
  "aspect_ratio": "9:16"
}
```

用户指定 DWD 双帧、静音和成片尺寸。

```json
{
  "model": "minimax-h3-dwd",
  "prompt": "蓝色方块平稳滑向画面右侧，保持固定机位。",
  "first_frame": "/Users/demo/Pictures/start.png",
  "last_frame": "/Users/demo/Pictures/end.png",
  "resolution": "576x1024",
  "generate_audio": false
}
```

Omni 纯参考图，第一张提供主体，第二张提供场景。

```json
{
  "prompt": "让 <Picture 1> 的蓝色小机器人走进 <Picture 2> 的白色展厅。",
  "reference_images": ["/Users/demo/Pictures/robot.png", "/Users/demo/Pictures/hall.png"]
}
```

## 3. 视频插件运行与恢复

### 安装和配置

参照 [pi-image-generation 的安装与投递约定](https://github.com/hoholidayx/pi-image-generation/blob/main/README.md)。独立 Pi 扩展包按 Bot 启用，支持隔离调试。配置建议放在 `~/.pi/agent/pi-video-generation/config.json`，维护 Bridge MCP 地址、输出目录、启用的 Bot 和可选的 `wakeOnCompletion`。任务库、输入快照与 MP4 保存在仓库外。

接入前核对 Bot 的工具权限、默认工作方式及 Skill 路由。启用直连的 Bot 优先使用 Pi 工具生成普通视频，用户要求画布工作时再进入 Toonflow。升级或首次启用后刷新 Pi 工具，检查真实注册的参数和说明。分别验证只安装视频、只安装图片和同时安装两者。

### 对 Agent 显示的任务状态

Pi 工具统一用 `task_id` 指代本地任务号，插件内部以 `remote_task_id` 单独保存视频的 Bridge 任务号。下表是 Pi 层建议的摘要，Bridge 原始状态保留在任务记录中。

| Pi 状态 | 判据 | 向用户说明 |
| --- | --- | --- |
| `pending` | 本地已保存，等待发送或确认受理 | 已加入本地队列，附任务号。 |
| `queued`、`running` | 已拿到远端任务号 | 已受理，按最新观察显示排队位置或执行阶段。 |
| `downloading` | Bridge 已完成，本地正在取片或校验 | 生成完成，正在取片。 |
| `completed` | 已校验的本地文件可用 | 返回原件链接及实际成片信息。会话投递进度另外记录。 |
| `uncertain` | 暂时无法确认提交或执行结果 | 保留任务号，提示待核实。 |
| `failed`、`cancelled` | 已确认失败或取消 | 标明发生阶段、错误码和下一步。 |

错误沿用 Bridge 的 `error_code`、`message`、`details`。例如，在有效首帧外又为 DWD 附加了独立参考图时，建议返回以下内容。字段名和修正提示由工具提供，模型无需分析堆栈。

```json
{
  "error_code": "invalid_request",
  "message": "DWD 仅支持首帧和尾帧。需要保留独立参考图时，请选择支持该输入的 Omni。",
  "details": {
    "field": "reference_images",
    "model": "minimax-h3-dwd",
    "submitted": false
  }
}
```

### 一次调用的生命周期

1. **本地留存。** 解析素材并保留槽位、顺序和重复引用。以会话、会话文件、来源分支条目和工具调用 ID 去重。生成本地 UUID，保存请求、输入快照和交付位置后才返回本地排队回执。对 Agent 只公开这个稳定的任务号。
2. **能力与受理。** 获取实例能力，解析并保存实际模型和有效参数。插件将本地 UUID 作为视频 `request_id`，将文件转为纯 Base64，去掉 `description`、`async` 等本地字段后调用 `video_submit`。持久化 Bridge 返回的独立 `task_id`、工作流、版本和准备回执。此时才可报告 Bridge 已受理。
3. **跟踪。** 后台用远端 `task_id` 调用 `video_status`，遵循 `status_detail.next_action` 和 `poll_after_seconds`。进度摘要可显示排队数、阶段、采样步、已耗时及整单 `eta.task`。只有阶段估计时注明范围。多任务错开查询。
4. **取片。** `completed` 后调用 `video_result`，从提交时的 Bridge 地址直接下载回执指定的 `download_path`。流式写入临时文件，核对任务、字节数与 SHA-256 后原子落盘。由 Bridge 负责 MP4 解码和音轨契约校验。文件可用后才报告本地完成。
5. **交付。** 异步任务在原会话分支空闲时展示一次可打开的 MP4，带标题、实际模型、成片尺寸、声音和耗时。同步工具已经成功返回的文件由当轮展示。交付标记和可选唤醒标记分别去重。Pi 退出后重开原会话继续，压缩上下文后仍能找回原件。

普通视频默认 124 帧、24 fps，启用声音时为 32 kHz 立体声。Windows 未指定尺寸时按首帧、尾帧、第一张独立参考图的顺序推断画幅。常见试跑尺寸为 `864x486`、`486x864`、`480x480`。Omni 与 DWD 均接受 `resolution` 传入自定义宽高。Windows 成片每边 32–1280 像素，预设与自定义尺寸共用对应模型的实测资源预算。Pi 传原始尺寸和素材，由 Bridge 完成偶数适配、内部 32 像素网格对齐及工作副本缩放。显示实际调整和原因，详细值保留在结构化回执。超过 180 秒标慢速，600 秒用于档位准入估算，客户端等待上限单独处理。[资源规则](native-jobs.md)

### 中断和错误处理

| 时点 | 插件处理 |
| --- | --- |
| 文件打不开、能力查询失败、参数冲突 | 明确尚未向生成接口提交，指出具体字段或文件槽位。 |
| 提交后响应丢失 | 在原 Bridge 用 `GET /api/v1/jobs?request_key=...` 找回远端任务。同键匹配多条旧记录时，按原任务 ID 核对。需要重放时沿用原键、模型、参数和快照。 |
| 查询断线、同步等待中断、Pi 重启 | 已有远端 ID 时只续查该任务。同步等待未完成则返回可续查的本地任务号，记录后续交付责任。 |
| 模型默认值、连接或 Bot 权限变化 | 恢复使用受理时记录的Bridge 地址和模型。原配置不可用时暂停并提示。 |
| 超出预算 | 展示触发项和同画幅建议尺寸。用户指定的尺寸或素材需要变更时，经确认后作为新请求提交。 |
| `inspect`、任务失败或幂等冲突 | 停止自动重提，保留任务号和原因。区分待核实与已确认失败。 |
| 成片下载中断、文件损坏或投递中断 | 从取片或投递阶段恢复。校验失败的临时文件不可交付，恢复过程沿用原生成任务。 |

## 4. 文档和 Skill

- [MCP 接入](mcp.md)前置最短调用路径，分别说明图片 PNG 内容块和视频直接下载、两种任务 ID、共享请求键及错误恢复。部署和运维细节通过链接按需展开。
- [图片 Skill](../skills/comfy-image-mcp/SKILL.md)专注图片，新增 `skills/comfy-video-mcp/SKILL.md`。两个 Skill 的名称、描述、工具名和示例都能独立匹配。视频 Skill 说明原始 MCP 使用的 Base64、远端任务号和免密下载路径。
- 视频插件随包提供面向 Pi 的简短使用说明和 Skill。开头给出“从上一张图生成样片”“指定 DWD 双帧静音”“Omni 纯参考”三例。优先展示本机文件参数、默认行为和错误处理。重拍与画布操作指向 [Toonflow 文档](toonflow.md)。
- 工具描述单独可读，标明必填素材、模型差异、默认有声、试跑画幅和自动交付。列出从 Toonflow 切换时容易混用的名称，例如视频模型用 `minimax-h3-dwd`，音频开关用 `generate_audio`，画幅用 `aspect_ratio`，成片宽高用 `resolution`。普通视频省略 `target_frames`。

## 5. 实施顺序与验收

| 阶段 | 验收条件 |
| --- | --- |
| 1. Bridge MCP 与文档 | 对第 1 节逐行回归。覆盖仅图片、仅 Omni、仅 DWD、双模型、启用和禁用参考及重拍的工具发现。比较 MCP 和 HTTP 能力，验证免密跨连接查询和下载、同键换模型冲突、旧任务可查。运行[项目离线检查](development.md#本地验证)。 |
| 2. 视频插件离线闭环 | 在临时 Pi 用户目录用模拟 Bridge 贯通工具注册、素材顺序、异步及同步交付。模拟每个持久化边界的断线和进程重启、重复工具调用、双会话并发、分支切换及重复唤醒。核对一次受理、一次交付和文件完整性。运行类型检查、测试和打包预览。 |
| 3. 图片联用与弱模型 | 图片插件生成的原图可直接用作首帧。分别用目标弱模型和常用强模型在新会话执行下列任务，记录实际工具调用、首次成功率、纠错轮次、上下文用量与交付结果。 |
| 4. 获准实机验收与发布 | 在同一 ComfyUI 上交替执行 Omni、DWD 和图片任务。核对成片解码、音轨、实际尺寸、排队与端到端耗时，验证 Orca 桌面和手机可打开成片。检查 Toonflow 原生路线。先发布兼容的 Bridge，再按 Bot 启用插件，保留回滚版本和在途任务。 |

### 弱模型验收脚本

后续真实弱模型验收沿用 Pi CC Switch 配置的 Mac Studio 供应商，选择 `mac-studio/qwen4-35b-a3b` 和 `high` 思考级别。核对实际请求里的模型和推理级别，避免误用 Windows 上的同名模型。

使用合成几何素材，向模型提交自然语言任务。分别测只提供工具说明、再加载相应 Skill 两种情况。使用同一批提示、素材和模型配置，记录样本数与失败原文。

| 用户任务 | 预期行为 |
| --- | --- |
| 画一个蓝色机器人，再把刚才那张图做成竖屏视频 | 一次图片生成、一次视频生成。直接用原图，Omni 约 480p，有声。 |
| 用首尾两张图跑 DWD，做成 576×1024，静音 | 一次生成，首尾顺序正确，成片无音轨。 |
| 第一张作人物，第二张作场景，生成方形视频 | Omni 有序独立参考，正确引用 `<Picture 1>`、`<Picture 2>`，试跑 480×480。 |
| 指定 DWD，同时要求额外独立参考图 | 解释冲突，零 GPU 提交，保留所有素材。 |
| 指定 DWD 1024×1024，超过当前预算 | 转述 Bridge 实际返回的限制与建议尺寸，零 GPU 提交。 |
| 已知第二张是姿态深度图，用它控制第一张人物的姿势 | 图片编辑显式传 `pose_control: true`，按回执说明是否生效。 |
| 断线后问“刚才那条片子好了没” | 用原任务号查询或恢复，返回进度或原件，新增生成数为零。 |

合格的日常单片任务只需一次模型发起的生成调用。后台轮询、取片和投递单独计数。记录从用户发起到本地文件可用的时间，并分别列出 Bridge 排队、执行、下载和投递耗时。将结果与相同输入的 Toonflow 路径比较。重复生成、丢失素材、错投会话或错误报告成片已交付均需修复后复验。

正式发布时同步各仓 README、Skill、发布记录及共享运维手册，分别记录源码提交、实际加载版本、启用范围、验收证据和回滚方式。
