# Breeze 配音：同一 MCP，独立 CPU 队列

> **适用范围**　本文描述 Ubuntu 的 `audio.cpp` 实现。Windows Bridge 0.30.0 不提供该服务，设置 `tts.enabled=true` 会阻止启动。Mac Studio 的 Breeze MLX 使用另一套协议，见 [代码审查与 Pi 插件迁移设计](pi-tts-migration.md)。下方历史验收记录不能证明当前实例可用。

Breeze 2 Q8 在 Ubuntu 的 CPU 上合成对白，不必等 GPU 空闲。宿主仍用原有 HTTP `/mcp` 或 SSH stdio，保存任务 ID，断线后可换一个传输取回 WAV。**随包配置默认关闭 TTS**；2026-12-03 的个人内网发行 `0.15.0 / 60df748` 已显式启用，以目标实例的配置和工具发现为准。[上线记录](mcp-rollout.md)包含中文实测；英文指导和英文标签来自模型卡，不是该次实机验收结论。不要为试用 TTS 切换无头模式、启动 GPU 或改 ComfyUI 的环境。

## Agent 怎么调

| 调用 | 要传什么 | 该等什么 |
| --- | --- | --- |
| `tts_submit` | 宿主生成的小写 UUID `request_id`、待朗读的原文 `text`；可选 `instruct`、整数 `seed`、`profile`、`voice_id` | 接受后返回 `task_id`、状态、实际 seed 和通道。受理不等于合成完成。 |
| `tts_status` | `task_id` | 返回状态、创建/开始/结束时间和 `status_detail`。可读 CPU 队列前方数量、配音阶段、执行耗时、可用的整单估时和再查间隔。 |
| `tts_result` | 原 `task_id` | 一条 `AudioContent`（`audio/wav`）及 `structuredContent`，包含 UUID、SHA-256、字节数、时长、帧数、采样率、声道、实际 seed、profile 和音色状态。 |

一个合成请求示例（UUID 仅示意，每个新任务由宿主分配）：

```json
{
  "request_id": "2e551478-a664-45a0-bc5d-c772d244d7ab",
  "text": "灯亮了！我还以为，今晚不会有人来了。",
  "instruct": "先是惊喜，逗号处缓一下，末句慢慢放轻。",
  "seed": 12345
}
```

- 配音指导由调用端组织。默认将原文原样提交，情绪、停顿、转折放进同语言的 `instruct`。若用户明确要加笑声等，再为 `text` 做带行内标签的独立版本，保留原稿。做默认读法 / 有指导 / 加标签对照时，用同一 seed，每项换新请求 ID，每次只改所比较的条件。
- `seed` 是 0–2147483647 的 JSON 整数，不是生图接口的十进制字符串。`voice_id` 最长 64 个字符，首位为 ASCII 字母或数字，其余可含点、下划线和连字符，不是文件名。
- 默认 `profile=breeze2-cpu`，实际 `lane=cpu`。若传 `voice_id`，只校验并保存意图：`voice_id_requested` 为原 ID、`voice_id_applied=null`、`voice_selection_supported=false`。采用模型默认的无参考音路径，不按 ID 选音色，不提供音色库、克隆或文件上传。指导会影响听感，独立请求间没有声线锁定。
- 同一 ID、相同参数重试不重复合成，省略 seed 的请求重放也沿用首次冻结的 seed。修改正文、指导、seed 或音色意图都属于不同请求；收到 `request_conflict` 时不擅自分配新 ID。断线或应答丢失先查状态；已结束的任务取原结果。失败与过期不能通过重复获取变成成功。
- 没有同步等待合成的工具、没有新增端口，也没有 OpenAI `/v1/audio/speech`。经授权的 agent 宿主安装**同一检出**的 [TTS Skill](../skills/comfy-tts-mcp/SKILL.md)；不必加载生图 Skill。两种传输及 Host/Origin 的既有边界见 [MCP 接入](mcp.md)。
- `tools/list` 应列出三个 TTS 工具（宿主可能加前缀）。用新生成、没有提交过的小写 UUID 调一次 `tts_status`，预期为 `task_not_found`；这是只读查询，不生成、不占 GPU。`/healthz`、图片探测脚本和单纯发现工具，均不代表合成或消息附件已验收。

例如 `phase=synthesizing`、`timing.running_seconds=23`、`eta.task=null`，可以转述“CPU 正在合成，这条任务已执行 23 秒”。出现 `eta.task.source=history` 时可补充同组任务推算的剩余时间范围。WAV 校验期间为 `verifying`，达到 `completed` 后由宿主取件。[共享状态字段](task-status.md) · [正式机九条配音的估时验收](mcp-rollout.md)

## 官方资料、标签与许可

BreezeBlue 的 [Agent Skill](https://docs.breezeblue.ai/skill.md)服务于云端 API/SDK/CLI；在[本地模型仓库](https://huggingface.co/BreezeBlue/Breeze-TTS-2/tree/3e28c5151381a722f1d8661b4118c298caa77aa4)和[官方推理代码](https://github.com/breezeblue-ai/breeze-tts/tree/a43d19e718b322e1cb3b2aa66f6d37d7945f4b21)没有找到随权重提供的本地 `SKILL.md`。Bridge 自有 Skill 借鉴[官方表演指导](https://docs.breezeblue.ai/guides/voice-instruction-prompting)，但只调本地 MCP，不需要云端账户，不将文本提交给 BreezeBlue。

[开放权重模型卡](https://huggingface.co/BreezeBlue/Breeze-TTS-2/blob/3e28c5151381a722f1d8661b4118c298caa77aa4/README.md)示范中英文各四类事件；例如中文 `[笑]` 放进 `text`（如 `[笑] 终于等到你了！`），而 `instruct` 仍只写怎么演。厂商托管版的 [Audio Tags 完整表](https://docs.breezeblue.ai/guides/audio-tags)对应 51 个语种的多语模型，不是本地 Q8 的白名单，部分拼法也不同。见[标签拼法、摆位和三段经典对白对照](../skills/comfy-tts-mcp/references/breeze-performance.md)。

官方 [PyTorch 源码](https://github.com/breezeblue-ai/breeze-tts/blob/a43d19e718b322e1cb3b2aa66f6d37d7945f4b21/LICENSE)为 Apache 2.0；[BreezeBlue 模型许可 v1.1](https://huggingface.co/BreezeBlue/Breeze-TTS-2/blob/3e28c5151381a722f1d8661b4118c298caa77aa4/LICENSE)是另一份许可，适用于权重、衍生模型（包括量化）和自托管输出。可用于研究、个人非商业创作和有限评测，不授予商业权利；生产或商业服务、对客/付费内容以及超出有限评测的组织内部运营须按条款取得单独书面许可。不要把内网部署或生成物归属当作商用授权。官方托管产品/API 的输出另看该服务条款。

## 宿主如何交付一份真附件

Pi 等宿主可能将 MCP 的音频压成模型可见的「音频」文本占位符，不代表文件已收到。**必须在宿主转换前**获取原始 MCP 返回。Ubuntu 端 `completed`、宿主校验并保存、消息系统确认附件发出，是三个不同的状态。

在已安装本项目 MCP 依赖的**附件宿主**检出根目录，配置 `MCP_URL` 为已确认的 Bridge 地址。以下命令只取已有任务，不提交新语音：

```sh
.venv/bin/python examples/tts_attachment.py \
  --url "$MCP_URL" --state-dir "$HOME/.local/state/bridge-audio" \
  --conversation "$CONVERSATION_ID" --task-id "$TASK_ID"
```

要从 SSH stdio 取件，将上述 `--url …` 换为 `--ssh-alias 已配置别名 --remote-root /opt/comfybridge`；远端目录由运维设置，不来自模型。示例沿用运维配置的主机密钥与非交互身份；若身份只在调用方的 `ssh-agent`，应使用已配置并验通的 MCP 客户端或明确配置 SSH 身份，示例不会替宿主传 `SSH_AUTH_SOCK`。`--wait-seconds` 只限制开始查询后的等待，不限制初始连接。收到 `tts_result_busy` 时按原 ID 重新取件。

[Bridge 宿主适配器](../examples/tts_attachment.py) 核验 MIME、任务 ID、Base64、SHA-256、实际 WAV 帧/字节和结构化元数据；按会话与任务 ID 原子保存，不把远端文件路径当作可打开附件。命令返回 `delivery_state=ready` 只表示本地附件就绪。对接宿主时，`deliver_once(state_dir, conversation_id, task_id, send_idempotent)` 使用稳定附件 ID 作为发送幂等键，只有回调返回真实外部消息 ID 才记为 `delivered`。如果平台不能按键去重，发送响应丢失时应先查证，不声称「只发一次」。交给模型的是简短附件引用与元数据，不是 Base64、私有路径或整段 stdout。示例不是 Orca/Pi 插件，不会发聊天消息或邮件。

宿主自行保管提交时记录的会话与任务归属，使用每个宿主账号、每套 Bridge 部署各自的私有状态目录。会话分区是本地落盘和去重，不是服务端身份验证；SHA-256 也只验证字节一致，不认证明文 HTTP 的来源。不要把其他部署相同 UUID 当作本次附件，不以模型给出的路径或会话标识代替宿主可信映射。缺少真实附件接线时，只能确认已取回或已保存，不确认发送或播放。

## Ubuntu 准备与配置

用部署用户准备独立的 CPU 运行时，推荐核验 [audio.cpp v0.9.3 Ubuntu x64 CPU portable 发行包](https://github.com/0xShug0/audio.cpp/releases/tag/v0.9.3)的 SHA-256 与 `--version`（`backends: cpu`）。不用旧 HIP 编译版，也不把 torch、ROCm 或 ComfyUI 节点加入 Bridge 的 Python 3.12 环境。在**隔离部署配置**中填写可信 CLI、模型及便携包动态库所处位置。示例为占位路径：

```toml
[tts]
enabled = true
cli_path = "/opt/breeze/runtime/audiocpp_cli"
model_path = "/opt/breeze/models/breeze-tts-2-q8_0.gguf"
library_dirs = ["/opt/breeze/runtime"]
scratch_on_tmpfs = true  # Ubuntu 上 /dev/shm 确认为 tmpfs 时才开启
```

第一版使用 audio.cpp 的单条请求序列：正文与指导放在任务私有 JSON 文件中，由 `--request-sequence` 读取，显式选择 `--backend cpu`。正文不进入命令行或 Bridge 日志。启用前检查部署版本的 `--help` 及[请求序列格式](https://github.com/0xShug0/audio.cpp/blob/v0.9.3/docs/usage.md#batch-inputs)，用合成文本验收；不支持该格式时不要退回命令行正文。动态库目录只配置给子进程，不改系统或 ComfyUI 的库搜索路径。请求方不得指定程序、文件路径、环境变量、设备或工作流。WAV 是 24 kHz、单声道、16-bit PCM；文件格式看实际字节，不靠扩展名。

| 私有配置项 | 默认值 | 含义 |
| --- | ---: | --- |
| `threads` | 4 | 每次合成的 CPU 线程数；独立 CPU 执行器一次只跑一个任务 |
| `scratch_on_tmpfs` | false | 启用后在 Ubuntu 已挂载的 `/dev/shm` 创建当前数据目录专属的私有暂存区；没有 tmpfs 时只报 TTS 不可用，不退回磁盘 |
| `max_pending` | 8 | CPU 通道内排队中与执行中的任务总数，独立于图片/视频限额 |
| `max_text_chars` / `max_instruct_chars` | 2000 / 600 | 每项正文及指导字符上限 |
| `max_duration_seconds` / `timeout_seconds` | 120 / 600 | 成品时长上限 / 任务运行墙钟超时；两者不是同一件事 |
| `retention_seconds` / `max_results` | 86400 / 32 | TTS lane 启用时按时间与数量收敛已结束结果；关闭 lane 后定期回收暂停。宿主已保存的附件有自己的保留策略 |

CPU 直接调用 audio.cpp，即使 ComfyUI 停止也可工作。共享 worker 内的 CPU 执行器和图片/视频执行分开，CPU 排队或运行计入整机防睡眠，不计入 ComfyUI 的按需启动。关闭调用会话不取消任务。已有睡眠门禁、主机策略与空闲宽限期仍有效；若部署禁用了空闲 inhibitor，本功能不会擅自开启系统策略。HTTP 的可信 LAN、无身份验证边界不变：能连到 MCP 的设备可提交；任务 ID 不是访问控制。妥善保护带正文的运行数据、WAV 与宿主回执，不提交 Git。

运行目录为 `<data_dir>/tts-jobs/`。已受理任务、冻结的 seed 和完成 WAV 存入自己的 `jobs.sqlite3`；工作时产生的私有请求文件会清理。v0.9.3 每次需要解包 GGUF 内嵌模型资产，单个 tokenizer 约 32 MiB；子进程临时文件单文件硬限 64 MiB，WAV 另按传播前的实际大小及音频时长严格校验。启用私有 tmpfs 可避免模型解包反复写 SSD，不会影响已受理队列或已完成结果的持久性。每个任务结束时不再保存其正文/指导。到期或超过保留数量时释放语音，保留小型 ID/指纹记录，重放不会生成第二份。不要手工删除防睡眠标记或编辑状态表来“解锁”。

**重启与排障：** 正常启用同一配置重启后，`queued` 续跑；被打断的 `running` 记录为 `failed/tts_interrupted`，不把半成品交出，也不自动重说一遍。主动关闭功能前应排空；在支持 TTS 的版本上禁用并启动 worker，会把遗留的排队/执行任务收为失败而不是无限防睡眠。配置文件能正常解析但 `[tts]` 节选项不合法时，不派发、不丢弃已经受理的排队任务；修复配置并重启后恢复。整个 TOML 文件存在语法错误则会妨碍 Bridge 启动。

| 收到的错误 | 怎么处理 |
| --- | --- |
| `queue_full` / `worker_unavailable` | 查独立 CPU 队列或 Bridge worker。配置刚调整时确认 worker 和前端的 TTS 配置一致；HTTP 健康不等于 TTS 已就绪。稍后用原请求重试，不用启动 ComfyUI。 |
| `sleep_unavailable` / `tts_result_busy` | 前者等主机睡眠/恢复门禁放行再提交；后者只是并发取音频太多，稍后按原 ID 再取。 |
| `tts_misconfigured` / `tts_storage_unavailable` | 查看 TTS 的私有配置、CLI/模型访问权限或 TTS 数据目录。其他图像/视频入口独立。 |
| `profile_disabled` / `profile_not_found` | 前者是预留但未启用的 profile，后者未注册。不要悄悄改为 CPU 或 GPU。 |
| `tts_timeout` / `output_invalid` / `tts_cli_failed` | 到期、WAV 格式/哈希不符或 CLI 失败均不给成品。核实限额、Breeze CLI 版本与独立环境，勿记录用户正文。 |
| `result_not_ready` / `result_expired` | 前者按原 ID 续查；后者先查宿主是否已取走，再由用户决定是否新建合成。 |

`gpu-comfy` 和 `cpu-comfy` 只是预留方向，当前都不接受任务，也不会自动换通道。以后若需要 CPU 画布节点，可在第二个隔离的 CPU-only ComfyUI 进程中执行；只有换设备不换进程，仍会占用同一实例的执行槽。后续串接配音和 GPU 视频时，方案是先在 CPU 端合成并校验 WAV，再作为音频输入排 GPU，当前未实现自动串联。将来 GPU TTS 进入现有 GPU 工作流的准入、温控和队列，不另起一个 GPU worker 抢卡。目前没有可直接投产的 TTS Comfy 节点或 GPU 图。

## 验收边界

| 证据层 | 结论 |
| --- | --- |
| Ubuntu 实机 | 官方纯 CPU `audio.cpp v0.9.3` 与 Q8 权重用文件请求合成；HTTP 与 SSH stdio 跨会话续查、幂等及原始 WAV 校验；隔离 Comfy 未监听、按需启动已开，语音没有唤起 GPU。正式保持原 Comfy 实例；音色 ID 返回未应用。4/8 线程实测记录在[发布日志](mcp-rollout.md)。 |
| 离线替身 | 假 CLI/Comfy 覆盖输出损坏、超时/进程组清理、未完成状态恢复、关闭或选项无效、GPU 派发被阻塞时 CPU 仍可合成。模拟电源策略验证了断线后继续保护、空闲宽限后释放；宿主发送回调和去重也在替身下验证。 |
| 未验或未实现 | 正式机保留 `sleep_guard.enabled=false`，只观测到 CPU 工作标记随状态增减，未验证真正系统休眠/持锁；未测真实 GPU 长任务并发下的延迟、显存与资源竞争。实际 WAV 已取件且测试邮件被 SMTP 接受，不代表 Orca/Pi 原会话附件可发或 iPhone 可播。两个 Comfy TTS 预留档位不会执行。 |

## 上线门槛与回退

1. 先在独立 checkout、独立 `data_dir` 和测试配置中跑离线用例（仓库根目录 `python3 scripts/check.py --offline`，需已有 uv、Python 3.12 与缓存）。两种传输以同一请求提交/重放/取件，校验 WAV、持久状态、异常/超时、断线恢复及宿主去重。假 CLI 只能证明协议和调度，不能证明音质或真机速度。
2. **Ubuntu 实机验收**：用没有 ComfyUI 的隔离后端地址跑真实 CLI，退出提交方后从另一连接续查、取回 WAV，确认未产生 Comfy 按需启动或 GPU 渲染。不要为验收打断生产 ComfyUI。获准时另用实际 GPU 任务并行提交，比较 GPU 任务延迟、显存、主机 RAM 与 IO。两条队列分开不等于共享硬件没有开销。
3. 同一段原文、同一 seed，比较 4/8 CPU 线程；记录墙钟、生成音频秒数、RTF（墙钟秒数÷音频秒数）、进程 CPU、逐核占用和峰值 RSS。如未刷系统页缓存，不将首轮标作完全冷盘。可用已安装的 `pidstat -t -u -r -p PID 1` 与 `mpstat -P ALL 1` 取样，不必常驻写盘。另取一组相同文本/seed、不同 instruct 试听情绪，不用音频时长推断表演效果。
4. 启用主机既有休眠策略的隔离测试中，验证排队、执行以及调用方断线后的保护；结束后按现有宽限期释放。再用真实 Orca/Pi 宿主把同一 WAV 送入原会话，在 iPhone 点开播放、断网重连不重复发件，才算端到端交付。
5. 正式切换前先暂停新接入，等 CPU、GPU 和 Comfy 队列收尾，并让宿主取走待交付 WAV。按已有 [worker 与前端切换流程](mcp.md#共享-worker-与切换)使用同一版本与私有配置重新连接。仅关闭 TTS 可设 `tts.enabled=false` 并重启 Bridge worker 和前端、重连 stdio；若直接回滚到 `0.14.2 / 01c1e97`，旧版既不会处理遗留 TTS 任务，也不读取其工作保护标记。应先排空、取件；紧急未排空回退时保留完整 TTS 数据，恢复兼容发行后对账。**不必删队列、权重或正式数据，也不必重启 GPU。**
