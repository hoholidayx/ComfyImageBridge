# Ubuntu：ComfyUI 工作流 SDK 与运行管理

这是运行在 ComfyUI 同一台 Ubuntu 主机上的独立包。提供 Qwen UNI 和 MiniMax H3 Image 的 MCP 生图接口、H3 Omni 的原生 HTTP 任务接口，以及 Python SDK、JSON CLI 和本机运维。[原生任务接口](../docs/native-jobs.md) · [MCP 图片工具](../docs/mcp.md)

工作流 SDK 使用独立的 Python 环境，ComfyUI、模型和 GPU 依赖由原部署提供。安装 `mcp` extra 后，Ubuntu 宿主可通过原生 stdio 启动连接，也可部署 HTTP 监听供内网客户端使用。两个入口共用独立后台 worker。[MCP 客户端配置与启停](../docs/mcp.md)

从 0.15.0 起可在同一 MCP 按实例启用 [Breeze 2 Q8 配音](../docs/tts.md)。它调用独立的 audio.cpp CPU 运行时，不在 ComfyUI 上排 prompt，不需要启动 GPU；不是 SDK 或单独的同步语音 HTTP 路由。

0.17.0 的 `mcp` extra 包含锁定版本的 `websockets`。共享 worker 在已有 ComfyUI 地址采集阶段与步数，HTTP、stdio 和原生视频查询使用本地观测记录。历史任务可继续按原 ID 查询，缺失观测的字段为空。[任务状态契约](../docs/task-status.md)

## 安装与配置

需要已有 Python 3.12、uv，以及正常配置的 ComfyUI、模型和自定义节点。在 Ubuntu 上保留完整仓库根目录，例如复制到 `~/workspace/comfy-workflow-api`：

```bash
cd ~/workspace/comfy-workflow-api
uv sync --locked
uv run comfy-workflow --help
uv run python scripts/check.py
```

有缓存时可执行 `uv sync --locked --offline`。`dependencies = []` 表示运行时无第三方 Python 依赖；构建阶段使用 hatchling。安装在独立 `.venv`，与 ComfyUI 环境分开。

编辑 [`config/settings.toml`](../config/settings.toml)：

| 项目 | 默认值与含义 |
| --- | --- |
| `base_url` | `http://127.0.0.1:8188`；管理功能面向本机 ComfyUI |
| `data_dir` | `data`；相对本包目录，也可用绝对路径 |
| `service.comfy_dir` | `~/workspace/ComfyUI`；展开当前用户主目录 |
| `service.run_script` | `run_comfyui.sh`；相对 ComfyUI 目录或绝对路径 |
| `service.uv_bin` | 空时使用 `COMFY_UV_BIN`、PATH 中的 uv，最后尝试 `~/.local/bin/uv` |
| `retention.max_tasks` | 保留最多 100 个符合清理条件的结束任务 |
| `retention.comfy_*_dir` | 留空时按 ComfyUI 根目录派生独立 input/output 子目录 |
| `sleep_guard` | 默认自动检测定时休眠。持锁时在队列空且无 lease 后等待 10 秒释放 |
| `environment_monitor` | 共享 worker 环境监控。按需启动默认关闭，多卡部署可指定目标 GPU 的 PCI 地址 |
| `tts.enabled` | 默认关闭；显式配置后独立 CPU 队列才可用。`scratch_on_tmpfs` 需验证 Ubuntu `/dev/shm` 是 tmpfs |

`COMFY_WORKFLOW_HOME` 可指定本包运行根目录；SDK 的 `WorkflowAPI(root=...)` 和 CLI 的 `--root` 可以显式指定。`COMFYUI_URL` 或 `--base-url` 可覆盖 SDK HTTP 目标；跨主机目标不允许执行本地文件清理。

## 工作流与模型要求

Qwen 的两个公开别名按档位共用已校验的工作流结构：`qwen-image-2.1-t2i` 和 `qwen-image-2.1-edit`。文生图移除参考图入口，编辑保留按顺序连接的 1–10 张 PNG；共享模型加载与 LoRA 分支，尽量复用 ComfyUI 缓存。显存常驻仍受 ComfyUI 内存策略和 GPU 状态影响。

[ChatR 90K](../workflows/chatr-omni-90k/manifest.json)、[ChatR v0.2](../workflows/chatr/manifest.json) 和 [原版快照](../workflows/manifest.json) 独立校验。用 `[qwen_image].chatr_backend` 选择 `"90k"`（默认）或 `"v0.2"`，先检查对应权重。所用权重包括

- `qwen-image-2.1-step90000-INT8-ConvRot-comfy.safetensors`
- `chatrlabs-omni-turbo-8step-fp32.safetensors`

- `qwen-image-2.1-omni-v0.2-INT8-ConvRot-comfy.safetensors`
- `chatrlabs-omni-turbo-v0.2-8step-fp32.safetensors`

- `qwen_image_2.1_int8_convrot.safetensors`
- `qwen3vl_8b_int8_convrot.safetensors`
- `qwen_image_2.1_vae_bf16.safetensors`
- `p_q_image_2.1_6_steps_v0.2_comfyui_bf16.safetensors`

ComfyUI 还需具备快照使用的 `TextEncodeQwenImage21`、`QwenImage21Cache`、`ResolutionSelector`、`ComfySwitchNode` 和 `SaveImageAdvanced` 等节点。本仓库不会安装节点或下载模型。更换模型、LoRA 或节点拓扑后须更新适配器并验证，不能只替换文件名假定兼容。

编译和生成使用本地快照，不依赖 ComfyUI UI 中的默认提示词。若需显式从 UI 同步，先确认部署默认模型与 UI 文件对应，90K 用 `ChatR-Omni-90K-8step-test.json`，v0.2 用 `ChatR-Omni-v0.2-8step-Edit-INT8.json`，原版用 `qwen-image-2.1-unified.json`。保存后执行：

```bash
uv run comfy-workflow sync-workflows
```

同步只读取默认模型的一份快照并校验两个档位。两个别名指向同一文件，新版本发布后清理上一份快照。拓扑不受支持时保留现有快照。每个任务保存快照版本与 SHA256；不会自动跟随上游模板更新。

## MiniMax H3 Image

在部署的私有配置启用 `h3_image.enabled` 后，MCP 可显式选择 `minimax-h3-image`。包内的 [H3 Image 执行图](../src/comfy_workflow_api/workflows/h3_image/graph.json) 使用 `MiniMaxH3ImageConditioning`、INT8 UNet、Qwen3-VL 32B NVFP4 AWQ 文本编码器与 FP16 VAE。派发前先检查本机加载器列出的文件和所需参考图槽位。输出为一张 PNG，采样固定 6 步。[实例参数](../docs/configuration.md) · [参考图预算](../docs/mcp.md#h3-image-参考图预算)

## Qwen UNI 生图参数

| `model` | `fast` | `quality` |
| --- | --- | --- |
| `chatr-omni` | 8 步 Turbo，CFG 1（默认） | 35 步，关闭 Turbo，CFG 5 |
| `qwen-image-2.1` | 6 步 Pruna，CFG 1 | 40 步，关闭 Pruna，CFG 1（默认） |

文生图与编辑均在请求中传 `model` 和 `preset`。默认 ChatR fast。每个后端共用一份快照，ChatR 两档均走 ModelSamplingFlux。回执 `sampling_config` 记录模型、档位和实际采样配置。ChatR Omni v0.2 固定使用 er_sde/simple，90K 和原版使用 Euler/simple，均为 KSampler、denoise 1，负向提示词为空。详见[模型和档位](../docs/configuration.md#uni-模型和档位)。

`prompt` 必填，最多 8000 字符，超限报错；`seed` 的输入范围为无符号 64 位整数。UNI 文生图保留调用者指定 seed，省略时固定为 0。UNI edit / image-to-image 在 SDK、CLI 和 MCP 的公共提交入口统一强制选取随机 64 位 seed，即使调用者传入固定 seed 也会替换；合法输入仍会校验。多图编辑按数组顺序连接 `<image1>`、`<image2>` 等入口。

**UNI edit 的 seed 在每个新任务准备时只选取一次。** 实际执行图、`seed_used`、`request_used`、采样记录及输出回执保持一致；原始请求另存用于审计。编译验证、上传、状态查询、取历史和不确定提交的对账不会再次随机，也不会重新提交。MCP 继续通过 SHA-256 来源索引排除参考图的已知 seed；所有 edit 都排除此次调用者传入的 seed。随机值不承诺跨进程、跨任务的全局唯一性。

`compile` 是不提交的预览：每次 edit 预览也会选取并返回实际预览用的 `seed_used`、`request_used` 和 `seed_policy`，但不为后续 submit 预留该值；后续新任务仍会重新选择。底层 `compile_graph` 对已准备请求保持确定性，内部多次编译不会改变一次提交的 seed。此策略只覆盖 Bridge 管理的入口，不修改手动 ComfyUI UI 或绕过 Bridge 的直接 `/prompt` 调用。

尺寸用 `output_size` 表达：

```json
{"mode":"explicit","width":512,"height":512}
```

```json
{"mode":"aspect_ratio","aspect_ratio":"9:16","megapixels":1,"multiple":32}
```

```json
{"mode":"follow_image"}
```

编辑默认使用 `follow_image`：ChatR 使用官方首图宽高公式，按 1 MP、宽高比 1:4 至 4:1、32 对齐生成空 latent。原版采样 latent 取自 `TextEncodeQwenImage21` 的尺寸输出，随第一张参考图经过缩放和 32 对齐后的尺寸变化。ChatR 的画布与参考图编码分辨率独立。`reference_resolution` 为 0–4096 且能被 32 整除，默认 1024，表示约 1024×1024 的像素面积并保留比例；0 表示按原始参考图尺寸做 32 对齐。跟随模式不会预先锁定原图像素宽高。

明确要求其他输出画布时可指定比例或宽高。支持比例为 `1:1`、`4:3`、`3:4`、`16:9`、`9:16`、`3:2`、`2:3`、`21:9`；指定宽高为 64–2048 且能被 32 整除，比例模式为 0.1–4 百万像素。例子均使用相对图片路径，CLI 相对于请求 JSON 所在目录解析。

## CLI 与 SDK

只编译，不向 ComfyUI 提交：

```bash
uv run comfy-workflow list-workflows
uv run comfy-workflow compile qwen-image-2.1-t2i --request examples/t2i.json
uv run comfy-workflow compile qwen-image-2.1-edit --request examples/edit-multi.json
```

真实生成与跨进程恢复：

```bash
uv run comfy-workflow health
uv run comfy-workflow submit qwen-image-2.1-t2i --request examples/t2i.json
uv run comfy-workflow status TASK_ID
uv run comfy-workflow wait TASK_ID --timeout 1200
uv run comfy-workflow fetch TASK_ID
uv run comfy-workflow cancel TASK_ID
uv run comfy-workflow run qwen-image-2.1-edit --request examples/edit-single.json --timeout 1200
```

所有命令输出 JSON。超时保留任务；提交响应不确定时记录原任务，不能重新提交来重试。取消只针对自身任务，运行中的取消是请求，需后续状态确认；不会清空全局队列。

```python
from comfy_workflow_api import WorkflowAPI
from comfy_workflow_api import batches

api = WorkflowAPI(root="/path/to/comfy-workflow-api")
task = api.submit("qwen-image-2.1-t2i", {
    "prompt": "A blue geometric robot beside colorful blocks, white background.",
    "model": "chatr-omni", "preset": "fast", "seed": 0,
    "output_size": {"mode": "explicit", "width": 512, "height": 512},
})
api.wait(task["task_id"], timeout=1200)
result = api.fetch(task["task_id"])
# 可选：batches.submit(api, alias, request, count=2)，count 为 1..4。
# Qwen 文生图 seed 从给定值或默认 0 递增。Qwen 编辑为每个子任务独立选取 seed。
```

`submit_batch` 支持已启用的 `minimax-h3-image`。H3 文生图和编辑显式传入 seed 时按子任务顺序逐张加一，首个子任务提交前校验整批的无符号 64 位范围。省略 seed 时，每个子任务独立随机一次，父回执的 `seed_used` 为 `null`。子回执和执行图均记录实际值。应答不明时沿用父任务 ID 查询。

SDK 提供 `health`、`list_workflows`、`compile`、`submit`、`status`、`wait`、`fetch`、`run`、`cancel` 和 `cleanup`。批次逐项排队，不增大 GPU latent batch。

## 服务管理与恢复

首先检查原有 `run_comfyui.sh`，再调用本包管理器：

```bash
bash ubuntu/scripts/comfyui-service.sh status
bash ubuntu/scripts/comfyui-service.sh start
bash ubuntu/scripts/comfyui-service.sh ensure_ready
bash ubuntu/scripts/comfyui-service.sh stop
bash ubuntu/scripts/comfyui-service.sh restart
bash ubuntu/scripts/comfyui-service.sh recover
bash ubuntu/scripts/sleep-guard.sh status
```

`status` 只读。`start` 和 `ensure_ready` 可能启动原脚本并执行真实 64×64 原版 UNI quality 烟测，队列忙时报告当前状态。就绪依赖 HTTP 健康、监听及进程归属、当前实例与恢复纪元的成功烟测，以及后续失效记录。

后台运行通过独立会话、nohup、`/dev/null` 输入和日志重定向脱离 SSH；记录 PID、启动标识、命令与日志。停止前验证归属、启动标识和进程组，遇到外来监听进程拒绝误杀；端口检测只认 LISTEN。普通停止保护活动生成，SIGINT 最多等待 120 秒，再自动升级 TERM/KILL；显式 recover 在确认异常与归属后按恢复策略处理，不再要求手动确认命令。SIGKILL 后仍不退出时报告可能的驱动等待，不反复重启或擅自重启主机。

管理器会离线检查原 ComfyUI uv 锁及同步计划；若受保护依赖将变化则停止。不会编辑原启动脚本、ComfyUI 锁文件或电源设置。用户明确授权的可选系统监控、邮件与睡眠协调安装方式见 [硬件监控与睡眠恢复](../docs/hardware-monitor.md)。

### 共享 worker 环境监控与按需启动

Bridge Monitor 统一执行派发、人工启停、就绪检查和睡眠恢复的运维规则。共享 worker 的环境观测在活跃时每 5 秒采样，空闲时每 15 秒采样。`ubuntu/scripts/bridge-worker.sh status` 和 `ubuntu/scripts/comfyui-service.sh status` 都显示 `environment`，包括温控状态和启动阻塞原因。占用巡检读取目标卡利用率、KFD 状态和进程证据，用 DRM 引擎计数和已有 AMD SMI 数据确认进程活动。不可核对的活动保持 `unknown`。服务实例或睡眠周期变化后，旧快照失效。

默认使用现有运维命令启动 ComfyUI。读过目标机的原 `run_comfyui.sh` 并完成实机验收后，可将 `[environment_monitor]` 下的 `auto_start` 设为 `true`。有待派发任务时，管理器确认旧实例退出、端口空闲、睡眠门禁开放，以及间隔 1 秒的连续三次 GPU 空闲采样，再经原脚本启动并执行渲染烟测。单次非零利用率重置空闲计数，连续两次非零才确认为占用。人工停止后，以停止完成之后新受理的任务触发启动。同一停机周期只尝试一次启动，失败原因见 `environment.startup`。运行中但未就绪由原管理入口处理。

启动脚本执行前，管理器在两份 SQLite 队列中复核仍需启动的任务。最后一个合格任务已取消或超时会结束本次检查，下一次合格请求仍可触发启动。`service_management` 表示已有管理操作，`management_owner_unknown` 表示持有者身份无法核实。环境监控只在确认原持有者退出、PID 复用或来自上次开机后清理管理登记。

已确认的外部 GPU 占用逐层返回 `external_gpu_busy`，该事件只写入环境状态和任务回执。待派发任务在确认占用时以同码失败。已交给 ComfyUI 的任务继续执行，查询时可附带环境错误。ComfyUI 管理其队列与模型缓存。用原任务 ID 续查同步等待中断的任务。

### 任务温控

图片、视频和运维烟测提交前登记实例、恢复纪元和 prompt ID。任务期守护脱离共享 worker，持续保护已提交任务。每秒只读目标 GPU 的热点温度和风扇 PWM。`pwm1` 的 0–255 换算为百分比，204 对应 80%。[AMDGPU 传感器接口](https://docs.kernel.org/gpu/amdgpu/thermal.html)

热点 **高于 100°C** 且 PWM **达到 80%** 同时连续超过 10 秒时，暂停新派发，并定向取消确认正在运行的受管任务。缺样、断档或任一条件失效会重置计时。已进入降温等待后，连续三次有效采样中热点均低于 97°C、PWM 均低于 80%，才恢复派发。确认中断的任务返回 `thermal_stop`，完成结果仍按原 ID 查询或取回。

休眠准备期间暂缓普通任务的定向取消。休眠被拒后，原实例和本次开机、恢复证据仍匹配的 prompt 继续受保护。守护优先处理降温时正在运行的 prompt，再逐轮核查离开队列的任务历史。恢复烟测的取消还要匹配本次恢复令牌与管理操作。

`environment.thermal` 显示热点、PWM、采样时间和降温状态。守护在内存循环保留最近 32 次采样，原子覆盖 `comfyui-service/thermal/state.json`，日志写到同目录的 `observer.log`。重启后继续核实降温。取消证据保存在对应任务目录的 `thermal-stop.json`。H3 的显存和可用内存继续写入独立资源摘要。

## 产物、防睡眠与清理

```text
data/
├── inputs/<task_id>/
├── runs/<task_id>/       # 请求、快照、执行图、提交回执、历史、结果、日志、outputs/
├── batches/<task_id>/
├── comfyui-service/     # 服务状态、日志与烟测记录
├── mcp-service/        # HTTP 进程状态和日志
├── bridge-worker/      # HTTP/stdio 共享 worker 的状态和日志
├── image-jobs/         # MCP 请求、图片与 seed 来源的 SQLite 数据库
└── sleep-guard/         # supervisor、lease、运行观测
```

结果包含 prompt_id、实际参数、各张 seed、尺寸、SHA256、服务端位置、耗时及版本信息。状态包含 `observed_at`、运行耗时与保守的 `stalled` 判断，指标缺失不会伪装成 0% GPU。

ComfyUI 的输入和输出使用专属 `input/comfy-workflow-api/<task_id>/`、`output/comfy-workflow-api/<task_id>/`。清理只触及经任务记录确认的本模块文件，拒绝符号链接和非本机目标；保护活动任务、未下载的完成任务和当前任务。

```bash
uv run comfy-workflow cleanup --dry-run
uv run comfy-workflow cleanup
```

| 范围 | 默认策略 |
| --- | --- |
| SDK 任务 | 最近 100 个可清理的终态任务。一起清理请求、执行图、输出及该任务在 ComfyUI 专用目录下的输入输出。活动任务、待核实提交、未取图及固定中的 SDK 结果均保留。MCP 已最终判定无法交付的结果可以清理。 |
| MCP 数据库 | 保留最近 100 个完成或失败任务的结果，淘汰 PNG、结果正文和已提交的参考图。保留 ID 和指纹防重提，保留 SHA-256 与 seed 作来源校验。这两类小记录随使用增长。SQLite 重用空闲页，新建库还启用增量空间回收。 |
| 批次与实例回执 | 子任务均已清理的批次、无现存任务引用的已退役服务实例，各保留最近 100 份。 |
| 普通日志 | MCP、ComfyUI、预检、任务温控、防睡眠、清理日志及任务日志，每份 8 MiB，每个日志保留 3 份归档。轮转保留当前文件的 inode，持续写入的进程可继续使用已打开的描述符。每次归档最近一个分片，检查间隔内允许临时超限。复制并截短的瞬间可能丢失并发写入的少量日志。 |
| 其他 | 就绪烟测按最近 10 份管理。硬件监控已发送邮件保留 30 天，内核去重游标保留 7 天。监控标准输出由系统 journal 管理。人工保存的验收报告、图片及旧版运维回执由维护者管理。 |

`retention.auto_cleanup` 默认开启。共享 worker 启动时执行维护，随后每 5 分钟检查一次，即使没有成功任务也会执行。SDK 成功取图也会触发任务数量清理。关闭 `auto_cleanup` 可停用自动文件维护，MCP 数据库仍按 `max_tasks` 淘汰图片。只运行 SDK 或已停止共享 worker 时，可用上方 CLI 执行完整维护。队列不可读取时推迟任务删除，本机日志仍可轮转。配置项见[配置说明](../docs/configuration.md)。

### 按主机策略防睡眠

`[sleep_guard].enabled = true` 开启自动检测。每次提交和取图时，运维层最多用 1 秒读取当前策略。设置为 `false` 时直接跳过检测。用 `ubuntu/scripts/sleep-guard.sh status` 查看 `idle_sleep_policy`、持锁进程和实际锁状态。

| 检测结果 | Comfy 行为 |
| --- | --- |
| `logind` | 运行中的 logind 配置了睡眠动作和有限的正数空闲超时。通过 `systemd-inhibit` 取得并核对 `idle:sleep` 阻止锁，可在没有图形会话时工作。 |
| `gnome` | GNOME 电源服务正在运行，用户会话处于前台，UPower 报告的当前交流电或电池档位设为挂起或休眠且超时大于零。通过 GNOME 获取并核对 `suspend:idle` 锁。 |
| `disabled` 或 `unknown` | 休眠关闭，或会话、权限、D-Bus、配置值等不足以确认。直接提交、排队和取图，跳过防睡眠进程、lease 和任务票据。 |

已确认定时休眠却无法取得锁时，Bridge 在上传和提交前复查策略。策略仍启用则返回 `backend_unavailable`，策略已关闭或无法确认则继续。实际挂起、恢复及 ComfyUI 的渲染就绪检查单独生效。检测使用宿主的只读接口。[GNOME 空闲策略](https://teams.pages.gitlab.gnome.org/Websites/help.gnome.org/system-admin-guide/logout-automatic.html) · [logind 管理接口](https://www.freedesktop.org/software/systemd/man/latest/org.freedesktop.login1.html)

图片和原生视频在受理时先登记，写入 SQLite 后由持久队列接续保护。即使 ComfyUI 尚未启动，休眠准备也会检查这两份队列和正在交接的任务。若启用 TTS，排队和运行的语音也通过独立持久标记参与主机保护，但不计入 ComfyUI 启动需求。休眠门禁生效时，新图像/视频请求返回 `backend_unavailable`，新语音请求返回 `sleep_unavailable`；已有请求仍可按原 ID 和参数重放。启用定时休眠时，共享 worker 会为持久队列恢复已退出的防睡眠守护。Bridge 与 ComfyUI 的队列清空且没有活动 lease 后，守护按宽限期释放锁。后端暂时不可读时，已有任务票据继续保护已提交工作。

## 验证范围

`uv run python scripts/check.py` 执行离线单元测试和快照完整性检查，不启动 ComfyUI、生成图片或触碰电源设置。

`uv run python ubuntu/scripts/verify_live.py` 会提交三个真实生成任务，并验证跨进程查询、等待、下载与输出尺寸。部署完成且获准生成时手动运行。`ubuntu/scripts/verify_sleep_guard.py` 使用隔离模拟队列验证本机策略。存在定时休眠时验证实际授锁和释放，同时模拟电源策略不可访问时的提交。
