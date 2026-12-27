# 从 Bridge CPU 配音迁移到 Pi 直连语音服务

## 2026-12-27 · 空闲一小时退出

[pi-tts-generation 0.1.2](https://github.com/hoholidayx/pi-tts-generation/tree/929dc85546a19d4c95a492c734a0df1616f486b5) 的 Studio 服务由进程自身计时，最后一个合成响应结束后连续空闲 3600 秒即核验归属并退出，释放 Breeze 内存。Pi 即将提交的预检用 `X-Pi-Speech-Submit: 1` 续期，普通巡检不续期。合成未完成时不退出，缓存命中仍完全在本机处理。下次未命中由现有 `ensureStarted` 路径启动。在运行目录的 `idle-seconds` 中填非负整数秒，`0` 表示常驻，启动时 `TTS_IDLE_SECONDS` 优先。Windows 的 ComfyUI 单独计时，继续关闭 Windows TTS。

## 2026-12-27 · Studio 按需启动已上线

[pi-tts-generation 0.1.1](https://github.com/hoholidayx/pi-tts-generation/tree/966c06b3d900bf31206bd23cbdda7eca501bde25) 已在 Mini 全局安装，Novia 的 Studio 后端启用 `ensureStarted`。下方早期方案与验收记录按各自日期阅读。Windows Bridge 继续关闭 TTS，本次未部署 Bridge。

- 段缓存未命中时先领取同一服务的执行槽，复查缓存后检查 OpenAPI 的 Speech POST 路由。仅在连接被拒绝时通过非交互 SSH 调用 Studio 现有的 `studio/service.py start`，复用文件锁和进程归属核验。Mini 再次确认健康后才交给 Speech 合成。无登录自启或后台重启策略。
- 预检或启动失败返回 `failed` 并注明当前段尚未提交。发送后失联仍为 `uncertain`，不自动重发。只读查询与缓存命中都不启动服务。
- 同一工作目录两个独立 Pi 进程在停服时并发请求，实测只启动一次、合成一次，两份 WAV 字节一致。停服后复用缓存，端口保持关闭。安装版使用正式配置和隔离 Pi 会话再次冷启动，6.64 秒 WAV 全流解码通过。部署和维护要求见[服务管理说明](https://github.com/hoholidayx/pi-tts-generation/blob/966c06b3d900bf31206bd23cbdda7eca501bde25/studio/README.md)。

2026-12-26 · 代码审查与设计稿。基线为 ComfyImageBridge 0.30.0（检出 `22b2683`）、pi-image-generation 0.1.0（`2c2f387`）、pi-video-generation 0.1.3（`21ce56e`）。下文的 Pi 语音工具、配置和输出目录均为提案，尚未发布。

## 建议决策

1. 在 `pi/pi_extensions/` 下新增与图片、视频插件同级的 `pi-tts-generation`。首个后端为 Mac Studio 上的 Breeze TTS 2 MLX 8bit。Pi 直接请求语音服务，Windows Bridge 继续专注图片与视频。单独配音不需要 GPU 队列、ComfyUI 或 Toonflow。
2. 把 OpenAI 风格的 `POST /v1/audio/speech` 作为传输方式，把 Breeze 特有的参考音、表演指导与采样参数放在适配器中。后续新增兼容服务只增加后端配置或字段映射。首版不引入额外的统一网关，不接入外部云服务。
3. 保留 Ubuntu 旧通道，冻结新增能力。先迁调用方和验收用例。待确认没有依赖、遗留任务已收尾、已有音频可取回后，单独决定是否删除旧通道。新插件不自动回退到旧通道。

## 现状与代码审查

| 范围 | 已核对的行为 | 迁移影响 |
| --- | --- | --- |
| [Windows 入口](../src/comfy_workflow_api/platforms/windows_gateway.py#L13-L19) | `tts.enabled=true` 在启动阶段抛错。正常启动也没有装配语音通道 | 直接改正式配置会影响整台 Bridge 的图片与视频服务。保持关闭 |
| [Ubuntu 装配](../src/comfy_workflow_api/gateway/bootstrap.py)和[执行器](../src/comfy_workflow_api/workflows/tts/executor.py) | HTTP MCP 与 stdio 共用独立 worker，CPU 线程串行启动 audio.cpp CLI，使用 GGUF 和 POSIX 进程监督 | 这条路径没有 Comfy 执行图，也没有 OpenAI Speech HTTP 服务。无需向其添加 MLX 运行时 |
| [MCP 注册](../src/comfy_workflow_api/gateway/protocols/mcp.py#L248-L281)和[语音协议](../src/comfy_workflow_api/gateway/protocols/mcp_tts.py) | 启用时提供 `tts_submit / tts_status / tts_result`，返回任务号和 MCP AudioContent。错误配置也可能注册工具并在调用时报告不可用 | 工具发现、服务健康、实际合成和附件可播放应分别验收 |
| [语音服务](../src/comfy_workflow_api/workflows/tts/service.py) | 只有 `breeze2-cpu` 可执行。两个 Comfy profile 只会返回禁用。旧 `voice_id` 仅登记意图，`voice_id_applied=null` | 旧音色名不得直接作为新参考音。迁移时逐个绑定并试听 |
| [持久队列](../src/comfy_workflow_api/workflows/tts/store.py) | UUID 对应请求指纹，省略 seed 时首次冻结。运行中断记失败，排队任务可恢复。结束后清掉正文，WAV 按保留策略回收 | 保留去重、恢复和清理原则。同步 HTTP 后端缺少 Bridge 式同键查询能力，需要新的异常处理 |
| [音频校验](../src/comfy_workflow_api/workflows/tts/audio.py)和[附件示例](../examples/tts_attachment.py#L33-L76) | 固定 24 kHz、单声道、PCM16，单份最长 180 秒、16 MiB。示例还要求 CPU profile 和未应用音色 | 校验完整 RIFF 和实际音频帧值得复用。旧附件解析器会拒绝已应用音色的回执，旧时长限制也不适用于长篇合并文件 |

**调用方有独立的迁移工作。** Novia 的工作区仍包含 `scripts/novia_tts.py`、`scripts/voices.json` 对应的配置入口和 `skills/comfy-tts-mcp/`。旧脚本把音色预设整理成指导与 seed，再查 Bridge 的三个工具。旧 Skill 要求在 Windows 缺工具时报告不可用。新插件验收后，先切换这套说明和记忆，再归档旧脚本及专属入口，保留表演指导和历史成品。不要让旧 Skill 与新随包 Skill 同时声明自己是唯一入口。

## Pi 工具设计

| 调用 | 职责 |
| --- | --- |
| `tts_generate` | 必填 `text`，原字原标点朗读。可选 `voice_id`、`instruct`、`seed`、`backend`、`async`、`description`。只在确实可调时公布 `speed`。省略后端和音色时使用当前 Bot 已配置的默认值 |
| `tts_status` | 传本地 `task_id`，只读查询原会话当前分支的状态、耗时、段落进度和 WAV 原件。查询不重合成、不重复投递 |

建议最小调用如下，示例音色名仅用于说明映射。

```json
{
  "text": "第一盏灯亮了。再往前走几步，我们就到家了。",
  "voice_id": "demo",
  "instruct": "开头轻声，第二句带一点笑意。",
  "seed": 44
}
```

- 默认异步。只返回本地任务号后结束当轮，空闲时向原分支交付一次。按 Bot 的 `wakeOnCompletion` 决定是否在交付后额外唤醒一次，日常无需定时轮询。同步 `async=false` 已显示最终链接时不补发、不唤醒；工具返回后会话中断且缺少可见链接时补交。
- 独立注册 `tts_status`，避免与视频插件的 `media_status` 同名或要求先装视频插件。若同一宿主还接入旧 MCP，迁移时核对工具前缀及冲突。未来统一查询可通过进程内事件向持有任务的插件取摘要，不跨插件读库。
- 工具描述只展示当前 Bot 能用的后端与音色别名。单后端只配一个默认值即可。路径、参考转录、模型文件名、Base64 和内部推理参数留在配置与适配器。未知音色、未配置默认音色或不支持的显式参数，在受理前说明原因和可选值。
- 输出建议为 `<Bot 工作区>/scratch/tts/<task_id>.wav`。回执给可点击原件、音频时长、采样率、声道、实际后端、音色映射版本、seed、段数和缓存命中情况。文件就绪、链接已展示、平台附件已送达、设备已播放分别记录。

## 媒体展示与模型上下文

上文列出的图片和视频插件版本是审查基线。消息处理参考 [pi-image-generation 0.1.1](https://github.com/hoholidayx/pi-image-generation/blob/da6be2644938236a4de2eb5e94054613570e7851/src/pi/history.ts) 与 [pi-video-generation 0.1.4](https://github.com/hoholidayx/pi-video-generation/blob/a1cae755d1843be6c238389b1c6b2f4c61116ca2/src/history.ts)。以下为 TTS 设计，尚未实施。

| 场景 | 约定 |
| --- | --- |
| 原会话展示 | 插件在原分支用本地 `assistant` 正文展示可点击的 WAV 链接。展示标记和成功正文共用唯一展示 ID，按任务号去重。原始记录用于恢复与补交，不能用模型上下文判断是否已投递 |
| 后续模型请求 | 仅在 `context` 副本中把确认成功的插件正文换成隐藏的 `pi-tts-generation.reference` 事件。Pi 先保留 `custom` 角色，在 `convertToLlm` 时转为 `user`。不调用 `sendUserMessage`，不增加用户气泡、不触发新回合。保留真实对话，过滤内部触发记录和中断的展示 |
| 自动唤醒 | `wakeOnCompletion` 开启时，按任务号合并这一次的结果和跟进要求。只给模型一条带来源的事件，其余任务的引用照常保留。之后去掉跟进要求。失败、取消或待核实时如实报告状态，不附虚构的原件路径 |
| 同步与只读查询 | 保持原生 `toolResult`，当轮返回展示所需的完整链接。后续简化历史回执，用户引用的链接、手写回答和其他插件事件保持原样。同步补交的本地正文按异步展示处理 |
| 压缩与分支摘要 | `session_before_compact` 同时处理历史和被拆开的回合前缀，`session_before_tree` 在副本中保留条目 ID、父 ID 和时间戳。统一使用带插件来源的纯文本引用。压缩后只补回原分支缺失的已交付原件，跳过当前请求已有的引用 |

模型收到的历史事件示例如下。标题和文件名只作为数据，省略展示 Markdown、朗读正文、参考音、参考转录和音频字节。

```text
[语音插件事件] 音频已展示，仅供引用。
任务 demo-01
标题 灯光旁白
时长 4.2 秒
音频文件 /example/scratch/tts/demo-01.wav
```

## 后端和音色

```text
Pi 会话 → pi-tts-generation → 跨进程队列与段缓存 → Speech HTTP 客户端
                                                     ├─ Breeze 适配器 → Mac Studio
                                                     └─ 其他兼容适配器（以后按需接入）
```

配置建议放在 Pi 用户目录的 `pi-tts-generation/config.json`。结构示例只用占位地址、模型和参考素材，实际配置留在部署环境。Studio 的现有可信局域网接口不需要 API Key。

```json
{
  "backends": {
    "studio": {
      "adapter": "breeze-mlx",
      "baseURL": "http://studio.example:8002/v1",
      "model": "/srv/models/breeze-8bit",
      "voices": {
        "demo": {
          "revision": "v1",
          "ref_audio": "/srv/voices/demo.wav",
          "ref_text": "院子里刚下过一场雨。"
        }
      }
    }
  },
  "bots": {
    "example": {
      "enabled": true,
      "defaultBackend": "studio",
      "defaultVoice": "demo",
      "wakeOnCompletion": true
    }
  }
}
```

每个音色固定一份参考音和准确转录。优先使用 Studio 上的稳定路径，先将选定参考音登记到长期保留的音色目录，避免依赖可清理的试听日志。也可由插件读取本机已配置的素材并编码为 Base64，不能把 Mini 的文件路径直接发给 Studio。参考音或转录更新后换版本，旧任务和缓存仍按原版本解释。只有确实送入参考音与转录才报告使用了参考，音色一致性仍需试听。

### 协议核对

对照 [OpenAI Speech 字段](https://developers.openai.com/api/reference/resources/audio/subresources/speech/methods/create/)、[mlx-audio 0.6.13 发布包](https://pypi.org/project/mlx-audio/0.6.13/)、[HTTP 请求模型](https://github.com/Blaizzy/mlx-audio/blob/v0.6.13/mlx_audio/server.py#L216-L236)、[推理参数组装](https://github.com/Blaizzy/mlx-audio/blob/v0.6.13/mlx_audio/server.py#L816-L877)及 [Breeze generate](https://github.com/Blaizzy/mlx-audio/blob/v0.6.13/mlx_audio/tts/models/breeze_tts/breeze_tts.py#L1064-L1139)。以下是上游源码核对，现场启动前还要比对安装版本及可能的本机补丁。

| 项目 | 首版处理 |
| --- | --- |
| 请求与返回 | 基址含 `/v1`，追加 `/audio/speech`。发 `model`、`input`、`response_format="wav"`。Breeze 显式 `stream=false`，读完响应再验证。HTTP 分块传输本身不代表模型流式生成 |
| 指导与音色 | 通用兼容端按能力使用 `instructions` 和 `voice`。Breeze 用 `instruct`、`ref_audio`、`ref_text`。模型中的 `voice` 是说话人标签，不承担参考音文件选择 |
| CFG | HTTP 请求模型没有 `cfg_scale`。原生默认值为 `None`，只有非空 `instruct` 且比例既非 `None` 也非 1 时才启用 CFG。对照组必须保留同一条非空指导 |
| 语速 | HTTP 接收 `speed`，该版 Breeze 的 `generate` 通过额外参数接收但未使用。首版可用指导表达节奏。精确倍速需验证后端实现或单独验收保调变速，并在回执标出处理方式 |
| 采样 | 对照时显式使用 `temperature=0.85`、`top_p=1`、`top_k=50`，固定同一整数 seed。短对白测试用 `max_tokens=375`。服务、模型配置和原生函数各有默认值，不能只传 seed 就视为同条件 |

## 队列、长文与恢复

**沿用 Pi 的交付习惯。** 参考图片插件的按 Bot 配置、动态工具说明和随包 Skill，参考视频插件的会话分支绑定、持久化、同步补交和写入暂停。新插件可独立安装。复用经过验证的行为与测试，不复制 Bridge 的 GPU 派发、温控、防睡眠、CLI 进程监督或视频轮询协议。

1. **受理。** 在本机共享 SQLite 中，以 Bot、会话文件与 ID、来源条目、工具调用 ID 去重。冻结后端地址、模型版本、音色版本、正文、指导、参数和每段 seed。省略 seed 时首次确定并保存。请求重放与用户主动要求另一次演绎分开处理。
2. **串行。** 多个 Bot 是不同 Pi 进程，进程内锁不足以保护 Studio。按实际服务实例共享一个执行槽，在事务中领取一个段落，附带持有者和续租。以段为调度单位，让长篇与短对白有机会交替。若未来其他主机也直连，需要由服务端统一限制并发。
3. **长文。** 先按自然段分组，过长段再按句界拆分，保留原文顺序、标点和标签。记录原文范围，验证没有丢句或重复。单段预算按实测语种、语速和长度标定。原生实现对每段最多循环 `max_tokens` 次，达到上限仍可能返回合法 WAV。检查首尾句，疑似截断标记待核实，不能仅凭解码成功判定完整。
4. **缓存。** 每段按实际后端与模型版本、音色素材版本和转录、精确文本、指导、有效 seed、采样配置及处理版本匹配。按 Bot 隔离。重用前检查音频仍可读，配置改变只重做受影响的段。同一任务恢复沿用冻结的 seed，跨任务比较或复用时显式指定相同 seed。缓存清理与用户收到的原件分开。
5. **合并。** 完整解码每段，检查采样率、声道、样本格式和有效帧，格式一致后按顺序拼接 PCM，最后只写一个 WAV 头。临时文件校验成功后原子发布。若采用流式协议，需另定分帧和结束信号，禁止直接拼接多份 WAV。
6. **恢复。** 本地排队可恢复，已校验片段可续用。同步 Speech HTTP 没有可依赖的远端任务号和按键查单能力。发送后失联、执行中进程退出或租约过期时，先检查完整落盘证据；无法确认则标记 `uncertain`，停止自动重发该段，待确认后再试。仅交付中断只补交，写盘受阻保留已保存段并说明哪些段无法恢复。
7. **计时。** 分列 Pi 排队、执行、总耗时及音频时长。整单从本地受理到合并校验完成，排队累计各段等槽时间，执行含请求、服务端等待、传输和本地校验合并。关联原分支的投递耗时另计。没有服务端观测时不声称知道纯模型推理时间。

## 实施顺序与验收

| 阶段 | 操作和通过条件 |
| --- | --- |
| 1. Studio 对照 | 先记录 Qwen4 可用性、响应时间、内存压力和 Swap。用现有独立运行时和已安装权重，按交接脚本临时启用 8002，验证 Mini 局域网可达。不要调整 Qwen4 服务。正式常驻前补齐独立启动、停止、重启、状态、日志与进程归属检查 |
| 2. 试听选路 | 每条短对白做 A 原生 CFG4、B 原生默认 CFG、C HTTP 默认 CFG。三组同正文、非空指导、参考音与转录、采样参数和 seed，分别复测 43、44、45。A/B 先沿用交接的流式 0.32 秒，C 返回完整 WAV。A/B 判断 CFG，B/C 若有差异，补原生非流式对照隔离解码方式。盲听音色、情绪、停顿、噪声、末句。仅当 CFG4 稳定更好时在同一运行时加薄适配并复测，不重装模型或并行常驻两份权重 |
| 3. 插件离线验证 | 模拟端检查字段映射、错误指导、同键去重、跨 Bot 串行、损坏 WAV、截断响应、重启与投递去重。拦截模型请求，核对唤醒及下一轮各只有一份同任务原件，角色为 `user`，摘要中没有助手展示模板。验证重启后可找回原件，独立安装及与图片、视频插件共存，关闭插件的 Bot 不出现工具和 Skill |
| 4. 端到端 | Mini 的 Pi 实际跑同音色三种情绪、一条数百字多段文本、双 Bot 并发和重复请求。核对分段文本、末句、跨段音色、单个 WAV、缓存命中无多余推理、原分支链接、一次异步唤醒与同步不重复。对比 Qwen4 合成前、中、后的响应与内存，记录实际影响，再决定启用范围 |
| 5. 切换与回退 | 先在指定 Bot 试用，核对工具与 Skill 各一份，再迁移旧 SOP。出现回归时停接新任务、保留原件和任务库、回到上一可用插件配置；旧 Ubuntu 已退役，回退不应默认唤起旧主机 |

## 旧代码处置清单

| 时点 | 范围 | 处理 |
| --- | --- | --- |
| 当前 | [旧 TTS 说明](tts.md)、[MCP](mcp.md)、[配置](configuration.md)、[上线历史](mcp-rollout.md) | 标明 Ubuntu 专属及 Windows 限制，保留旧契约、历史和测试 |
| Pi 验收后 | [旧 Skill](../skills/comfy-tts-mcp/SKILL.md)、[表演资料](../skills/comfy-tts-mcp/references/breeze-performance.md)、Bot 脚本与说明 | 复用表演指导、原文分离、核验方法。清除误导新路径的默认指令，历史记录仍可查 |
| 确认完全退役后 | [workflows/tts](../src/comfy_workflow_api/workflows/tts/)、[mcp_tts.py](../src/comfy_workflow_api/gateway/protocols/mcp_tts.py)、附件示例和专属测试 | 单独提交删除。先排空并取件，核对旧库与 `work.pending`。禁用后启动旧 worker 会把未结束任务收为失败，不能用它代替排空 |
| 同一次退役 | `gateway/{app,bootstrap,worker}.py`、`gateway/protocols/{mcp,mcp_status}.py`、`operations/bridge/worker_control.py`、`queue_demand.py`、`task_status/{queues,view}.py`、配置样例和交叉测试 | 收回语音注册、配置指纹、就绪判断、CPU 观测与睡眠标记引用。保留图片、视频共用的状态与电源保护逻辑，回归跨平台启动、工具发现、排队和取件。H3 成片音轨及音频参考独立保留 |

## 本轮证据边界

- 在 Mac 本地运行 `test_tts*.py` 29 项与 `gateway.test_task_status` 9 项，全部通过。离线调用 Windows 装配函数并注入启用配置，复现拒绝启动。未连接正式 Windows、Ubuntu 或 Studio 服务。
- Mini 本地三条交接试听 WAV 通过旧校验器及 FFmpeg 全流解码，均为 24 kHz 单声道 PCM16，时长 12.72、12.24、13.92 秒，合计 38.88 秒。只核验文件，未对音色或情绪作听感判断。当前本地试听目录只见这三条，参考音与运行记录应在 Studio 走查。
- 交接中的 17.9 秒总生成时间、约 2.17 倍实时、首段约 0.19 秒和 MLX 峰值约 5.27 GiB 来自此前原生运行。HTTP 端到端延迟、实际 CFG 效果、长文完整度、语速控制与 Qwen4 共存均待实测。

在仓库根目录使用已有的 Python 3.12 环境和 MCP 依赖复核旧通道。测试使用合成素材、本机回环与替身进程。

```sh
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src:tests .venv/bin/python -m unittest discover -s tests -p 'test_tts*.py'
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src:tests .venv/bin/python -m unittest gateway.test_task_status
```
