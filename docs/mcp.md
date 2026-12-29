# MCP 部署与接入

## Agent 直接调用

可信局域网内只需 Bridge 地址，图片、视频和配音工具均无需 API Key 或令牌。先从 `tools/list` 读取当前部署的工具、模型和参数。宿主保存请求 ID，把原始 PNG 转成纯 Base64，按素材角色和顺序填入工具参数。下表使用 Bridge 原始工具名。

| 目标 | 最短路径 | 任务号和交付 |
| --- | --- | --- |
| 当场取一张图 | `image_generate` 传 `request_id`、`prompt`，编辑时加 `images` | 图片的 `request_id` 同时是 `task_id`。成功时从 `content` 取 PNG，超时后用原 ID 续查。 |
| 后台生图或编辑 | `image_submit` → `image_status` → `image_result` | 任务完成后保存 PNG，核对 `structuredContent.sha256`。 |
| 生成一条视频 | `video_capabilities` → `video_submit` → `video_status` → `video_result` | 视频的 `request_id` 用于幂等重试。保存受理回执另发的 `task_id` 查进度和取片，按 `download_path` 直接下载 MP4。 |

按 `status_detail.next_action` 决定下一步。参数错误先读 `error_code` 和 `message`，按 `details.field` 定位参数。例如图片 `seed` 传数字时，`details.example` 给出字符串 `"42"`。在支持声音开关的实例误传 `generateAudio` 时，`details.suggested_field` 给出 `generate_audio`。成片像素超限时读 `details.limits` 和 `details.suggested_resolution`。修改参数后作为新请求提交，重试同一请求则复用原 ID 和原素材。

客户端按用途安装 [图片 Skill](../skills/comfy-image-mcp/SKILL.md) 或 [视频 Skill](../skills/comfy-video-mcp/SKILL.md)。Pi 图片插件直接接受本机文件引用，其工具参数见 [Pi 客户端](#pi-客户端)。

## 连接方式

Streamable HTTP 的 `/mcp` 与 Ubuntu 原生 stdio 提供同一组生图工具，可选择 Qwen UNI 和实例启用的 MiniMax H3 Image，支持单次调用等待出图、后台提交和有序参考图编辑。两个 MCP 传输共用图片队列。模型和档位从 `tools/list` 中的提交工具获取。

H3 视频使用启用模型后的 HTTP MCP 视频工具或同一 Bridge 的原生 `/api/v1/jobs`。两个入口共用任务和幂等键。[视频工具](#视频工具) · [H3 原生任务接口](native-jobs.md)

Ubuntu 的同一 MCP 入口可按实例启用 [Breeze CPU 语音工具](tts.md)。它们使用独立 CPU 队列，不要求 GPU 或 ComfyUI 就绪。Windows Bridge 不注册这三个工具。[Mac Studio 与 Pi 的接入设计](pi-tts-migration.md)使用独立的语音 HTTP 接口。

## Windows 部署

参照 [Windows 独立部署](../windows/README.md)。使用 HTTP MCP，无需 stdio 或独立 worker 脚本。

## Pi 客户端

使用 pi-image-generation 时，在 `~/.pi/agent/pi-image-generation/config.json` 中将 `backends.comfybridge.url` 指向 `/mcp`。扩展把 Pi 的 `image_generate` 和 `image_edit` 转成 `image_submit`、`image_status`、`image_result`。即使 Pi 使用 `async=false`，插件也通过这三个工具等候和取图，MCP 同步等待参数只影响直接调用 Bridge 的 `image_generate`。使用插件无需在 Pi 重复注册 Bridge MCP。编辑按顺序上传 PNG。直连其他供应商的 Images 接口由 Pi 扩展单独配置。

直接使用 Pi 原生 MCP 工具时，把仓库 `skills/comfy-image-mcp/` 连同 `references/` 安装到 Pi 用户目录 `~/.pi/agent/skills/comfy-image-mcp/`。将以下条目合并到 `~/.pi/agent/mcp.json` 的 `mcpServers`，用正式服务地址替换示例地址。保留其他服务的配置。超时留出超过 `image_generate` 最长等待 180 秒的传输余量。

```json
{
  "comfybridge": {
    "url": "http://192.0.2.10:8787/mcp",
    "timeout": 240,
    "description": "ChatR Omni 与原版 Qwen Image 2.1 UNI 文生图和参考图编辑。按实际工具枚举选择 model 和 preset，支持任务续查与 PNG 取件。"
  }
}
```

新会话自动加载。已打开的交互会话用 `/reload` 刷新 Skill 和配置。只更新服务端时可用 `/mcp reconnect comfybridge`。检查 `mcp__comfybridge__image_submit` 和 `mcp__comfybridge__image_generate` 的模型与档位枚举。两者均应列出 `chatr-omni` 与 `qwen-image-2.1`，档位只列 `fast` 和 `quality`。工具列表由 Bridge 下发，Pi 无需保存一份静态档位表。

## Ubuntu 部署

在 Ubuntu 上以管理现有 ComfyUI 的同一用户运行。保留完整仓库根目录、现有 `config/settings.toml` 和数据目录。新配置使用 `mcp.host = "lan"`。从回环部署升级时，先确认没有正在执行的任务，将现有配置中 `[mcp]` 的 `host` 改为 `"lan"` 或实际的可信内网 IPv4。MCP 管理脚本通过 Linux pidfd 确认被停止的进程。

```bash
uv sync --locked --extra mcp
ubuntu/scripts/mcp-service.sh start
ubuntu/scripts/mcp-service.sh status
```

`ubuntu/scripts/mcp-service.sh` 管理 HTTP 监听，支持 `start`、`stop`、`restart` 和 `status`。运行记录和日志位于 `<data_dir>/mcp-service/`。启动时验证 PID、监听归属和 `/healthz`。停止 HTTP 后，其他 stdio 会话和后台 worker 继续运行。ComfyUI 就绪由 `ubuntu/scripts/comfyui-service.sh status` 单独检查。

```toml
[mcp]
host = "lan"
port = 8787

[image_jobs]
max_pending_tasks = 8
```

`lan` 在启动时选择已连接的物理网卡上唯一的 RFC 1918 IPv4。多地址、桥接网卡或 VLAN 环境可直接填写指定的私网 IP，可用 `ip -br -4 addr` 查看。已运行的 MCP 用 `ubuntu/scripts/mcp-service.sh restart` 应用设置。`status` 中的 `host` 是实际绑定的地址，`owned_listener` 和 `healthy` 均应为 `true`。ComfyUI 仍使用本机回环端口 8188。

客户端使用 `http://<Ubuntu 内网地址>:8787/mcp` 通过局域网直连。可先用 `curl --noproxy '*' http://<Ubuntu 内网地址>:8787/healthz` 检查 Bridge 的 HTTP 与共享 worker。TTS 和 ComfyUI 就绪情况需单独核对。入口使用明文 HTTP，校验 Host 与浏览器 Origin。图片和配音凭任务 ID 取件。能访问服务的客户端可以列出视频任务、下载结果和取消等待派发的任务。

## Ubuntu 原生 stdio

在 ComfyUI 所在的 Ubuntu 上安装同一固定检出和 `mcp` extra。宿主用部署账号启动前台子进程，以 stdin/stdout 交换 MCP 消息，日志写入 stderr。下面将 `/opt/comfybridge` 作为部署目录示例。

```json
{
  "mcpServers": {
    "comfy-image": {
      "command": "/opt/comfybridge/.venv/bin/comfy-image-mcp",
      "args": ["--transport", "stdio", "--root", "/opt/comfybridge"]
    }
  }
}
```

默认读取部署目录的 `config/settings.toml`。使用私有配置时，在宿主的 `env` 里设置绝对路径 `COMFY_BRIDGE_CONFIG`，HTTP 和 worker 管理命令使用同一配置。stdio 在 HTTP 停止时也可启动。首个连接会拉起或复用后台 worker，可为宿主预留 30 秒启动时间。已有任务也会恢复处理。

stdio 输入每行是一条 UTF-8 JSON-RPC 消息，最大 48 MiB。超限会关闭当前会话，诊断写入 stderr。宿主取消工具调用或关闭 stdin 会释放本次等待，已受理任务仍由 worker 执行。以原任务 ID 重连任一传输即可续查。

## 共享 worker 与切换

- 在部署目录执行 `ubuntu/scripts/bridge-worker.sh status` 查看 `healthy`、`lock_owner`、进程身份和日志位置。脚本支持 `start`、`stop`、`restart`。状态与轮转日志位于 `<data_dir>/bridge-worker/`。worker 独占 `image-jobs/worker.lock`，管理脚本按 Linux 内核锁归属、PID、启动标识和命令核对进程。
- 关闭最后一个前端后，worker 继续运行。需要停整套 Bridge 时，暂停宿主重连、关闭 stdio 会话，停止 HTTP，再用同一检出的 worker 脚本停止 worker。再次建立 stdio 会话或启动 HTTP 会重新拉起 worker。
- 升级或回滚前先暂停接入，等图片、原生视频、ComfyUI 及启用的 CPU 配音队列排空，并取走需要的 WAV。先用原发行脚本停止 HTTP，再停止独立 worker（若有）。确认 `lock_owner` 为 `null`，归档与检出路径绑定的进程记录后切换固定检出。
- `lock_conflict` 表示实际锁持有者与当前部署记录不符。检查原检出、配置路径和持有进程，由其所属部署执行停止。`deployment_mismatch` 表示 worker 的执行配置已改变，待队列收尾后用同一检出重启 worker 并重连前端。`worker_unavailable` 时仍可查询已存任务和结果。

## 工具契约

下面是四个生图工具。启用 TTS 后，`tools/list` 另含 `tts_submit`、`tts_status`、`tts_result`，两种 MCP 传输共用同一份 [TTS 契约](tts.md#agent-怎么调)。启用视频模型的 HTTP 实例同时提供[视频工具](#视频工具)。

| 工具 | 输入 | 输出 |
| --- | --- | --- |
| `image_generate` | 与 `image_submit` 相同，可选 `wait_timeout_seconds` | 等待并返回一张 PNG，结果格式同 `image_result` |
| `image_submit` | `request_id`、`prompt`，可选 `model`、`preset`、`size`、`seed`、`images`、`pose_control`。传 `pose_control: true` 显式请求 PoseStudio。 | `task_id` 和 `state` |
| `image_status` | `task_id` | `task_id`、`state`、`status_detail`，有错误时附 `error_code` |
| `image_result` | `task_id` | 一张 PNG 的 MCP `ImageContent`，结构化字段包括 `task_id`、`width`、`height`、`sha256` 和 `seed_used`。ChatR 和原版 UNI 任务还包括 `model` 和 `preset` |

- `request_id` 是框架在调用前生成并保存的标准小写 UUID，同时也是返回的 `task_id`。重试须提交相同的模型和档位。省略参数始终按默认值解析。显式改模型、改档、修改提示词或改变参考图顺序会返回 `request_conflict`。
- `image_submit` 和 `image_generate` 用 `model` 枚举列出可用模型。日常使用默认 `chatr-omni`，原版 Qwen 选 `qwen-image-2.1`。快速出 2K 或换画风选 `minimax-h3-image`，省略 `preset`。H3 建议使用 1–4 张参考图，实际张数上限看 `images` 说明。
- `prompt` 最多 8000 字符。ChatR 和原版 Qwen 用 `preset` 选 `fast`（速度）或 `quality`（细节），默认档位见工具说明。H3 只有一种画质，兼容字段中的档位无需转述。结果保留 `sampling_config` 供诊断。[模型和档位](configuration.md#uni-模型和档位)
- `size=auto` 时，文生图使用 1024×1024，ChatR 编辑按首图比例生成约 1 MP、32 对齐的画布，原版 Qwen 编辑跟随首图经编码后的尺寸。H3 编辑跟随首图，长边上限 2048，宽高按 32 对齐。也支持 `宽x高`，每边为 64 至 2048 且为 32 的倍数，以及比例 `1:1`、`2:3`、`3:2`、`3:4`、`4:3`、`9:16`、`16:9`、`21:9`。
- 省略 `images` 或传空数组即文生图。编辑接收有序的 PNG Base64 字符串。Qwen 上限 10 张。H3 默认上限 2 张，部署可按实测设至 16 张，实际张数和编码像素预算均须满足。每张最多 20 MiB、每边最多 8192 像素、面积最多 3200 万像素。Base64 解码后的 PNG 文件合计最多 32 MiB，HTTP 请求体上限 48 MiB。参考图由框架发送原始字节。Qwen 用 `<image1>`、`<image2>`，H3 用 `<Picture 1>`、`<Picture 2>` 指代相应位置。[H3 编码预算](#h3-image-参考图预算)
- `pose_control` 是布尔开关，默认 `false`。传 `"pose_control": true` 表示调用方显式请求 PoseStudio V3。Bridge 不识别或校验哪张图是深度图，也不会根据图片张数开启开关。当前仅在 ChatR Omni v0.2 收到恰好两张参考图时生效，`fast` 和 `quality` 均可用。其他 ChatR 和原版 UNI 请求会忽略 `true`。H3 Image 明确拒绝 `true`，返回 `invalid_request` 和 `details.field=pose_control`，同 ID 重放也适用。用同一任务 ID 重试须保留原开关值，沿用受理时的后端。缺少节点或权重时，任务返回 `pose_control_unavailable`。[调用示例](#用姿态参考深度图编辑)
- `seed` 和 `seed_used` 使用无符号 64 位整数的十进制字符串。H3 文生图和编辑都采用显式 seed，省略时在受理新任务时随机一次，重试或重连沿用已保存值。Qwen 文生图保留显式 seed，省略时默认 `0`。每个新 UNI 编辑由公共运行时强制选择随机 seed；合法显式 seed 仍会校验，但不会用于执行。MCP 继续通过 SHA-256 来源索引排除参考图的已知生成 seed。原请求 ID 的重放、状态和结果查询不会重抽 seed，`seed_used` 始终是实际执行值。

任务状态为 `pending`、`submitting`、`queued`、`running`、`completed`、`failed`、`submission_uncertain` 或 `expired`。`completed` 时取图。提交应答丢失或已提交任务的后端状态无法查证时，进入 `submission_uncertain`，框架使用原任务 ID 续查。服务在 `wait_timeout` 窗口内自动查证，超时后保留待诊断状态并释放队列名额，框架可停止轮询。已启用[七天清理](media-retention.md)的 Windows 实例从任务完成时起保留图片、视频 7 天。长期使用请另存。其他实例的图片保留数量由 `retention.max_tasks` 控制。过期任务的请求 ID 仍用于防止重提。

工具业务错误携带 `error_code`。`worker_unavailable` 时检查 Bridge worker，`backend_unavailable` 时单独检查 ComfyUI 的渲染就绪。`h3_image_unavailable` 时从 worker 日志查出失败的加载器或输入项，再核对模型文件、文本编码器的 `minimax` 类型及参考图槽位。`queue_full` 可稍后沿用原请求 ID 重试。遇到 `invalid_request` 或 `request_conflict` 时核对参数及原请求，取图时按 `task_not_found`、`result_not_ready` 或 `result_expired` 处理。

共享 worker 确认目标 GPU 有外部活动时，受理前直接返回 `external_gpu_busy`，已受理且尚未派发的任务变为 `failed` 并记录同码。已交给 ComfyUI 的任务继续执行，`image_generate` 返回该错误及原任务 ID，`image_status` 在仍可确认占用时附带 `environment_error` 的 `code` 和 `observed_at`。按原 ID 续查和取图。启用按需启动且休眠门禁开放时，ComfyUI 未就绪的请求可以先入队。系统准备休眠或正在恢复时，新请求返回 `backend_unavailable`，已有任务可以用原参数重放和查询。[共享 worker 环境监控](../ubuntu/README.md#共享-worker-环境监控与按需启动)

降温等待时，新图片任务保留在 `pending`。确认温控中断后，`image_status` 返回 `failed/thermal_stop`，同步工具返回同码和原任务 ID。[任务温控](../ubuntu/README.md#任务温控)

ComfyUI 已完成但取图暂时失败时，服务在 `wait_timeout` 内重试取图。产物缺失或取图超时记录为 `output_unavailable`，PNG 分块或压缩像素流损坏、扫描行不完整、过滤器无效，或尺寸、SHA-256 与回执不符时，任务记录为 `output_invalid`。归档恢复和读取旧结果都会复核 PNG。已确认损坏的旧结果保留原任务 ID 和指纹，再次取图返回 `output_invalid`。

状态工具在 `tools/list` 公布 `outputSchema`。例如 `phase=sampling`、`progress.current=12`、`progress.total=40` 表示采样已走到第 12 步。回答“何时能取图”时读 `eta.task`，只有 `eta.phase` 时可说明本阶段预计还要多久。[状态详情与完整回执示例](task-status.md)

同一宿主跟踪多个任务时，按各自的 `poll_after_seconds` 错开查询。HTTP 部署的 Uvicorn 并发上限为 8，连接也计入限额。遇到暂时的 HTTP 503 或 MCP 传输错误，可退避后重查原任务 ID。正式验收中，图片和配音同时密集轮询曾触及该限额，减少并行请求后成功续查并取件。[正式机验收](mcp-rollout.md)

### 用姿态参考深度图编辑

显式请求时，受理回执和状态的 `pose_control_supported` 表示该任务固定的后端与参考图数量是否匹配。完成后从 `image_status` 或 PNG 的 `structuredContent` 读取 `pose_control_applied`。该值来自本次执行图的模型节点。为 `false` 时，`pose_control_reason` 可为 `requires_exactly_two_references`、`requires_chatr_v02` 或 `pose_node_absent`。执行前、失败、普通请求及缺少证据的旧任务可能没有该字段，缺省表示本次回执未给出执行结论。

如果 ComfyUI 的 PoseStudio 检查遇到临时连接故障，任务会保持 `pending`，在部署的 `wait_timeout` 内由 Bridge 自动重试。沿用原任务 ID 查询即可。等待到期返回 `backend_unavailable`。已确认缺少加载节点或 LoRA 权重时返回 `pose_control_unavailable`。

由调用方确认哪张是姿态深度图，并在需要用它控制姿态时显式设置 `"pose_control": true`。ChatR Omni v0.2 的两张参考图可按任意先后顺序传入，深度图在第 1 或第 2 张都可启用 PoseStudio。提示词要用实际图片编号指定姿态和人物来源。普通 UNI 编辑支持 1–10 张 PNG。三张或更多图时，所有参考图都按传入顺序参与普通编辑，即使传了 `true`，PoseStudio 也会旁路。

以下参数可传给 `image_submit` 或 `image_generate`。部署须选用 ChatR Omni v0.2。宿主生成新的 `request_id`，并用两张 PNG 的 Base64 字符串替换 `images` 中的占位内容。示例先传人物参考图，再传已知的姿态深度图。

```json
{
  "request_id": "4ef4babb-4f1a-42b2-b844-9582821fd653",
  "model": "chatr-omni",
  "preset": "fast",
  "prompt": "让 <image1> 中的人物采用 <image2> 深度图中的姿势与镜头构图，保留 <image1> 的人物特征。",
  "images": ["CHARACTER_REFERENCE_PNG_BASE64", "POSE_DEPTH_PNG_BASE64"],
  "pose_control": true
}
```

换序时更新提示词中的图片编号并使用新的 `request_id`。如果要对比顺序的影响，可以显式指定相同的画布尺寸，避免 `size=auto` 随首图宽高比变化。编辑在公开入口会随机选 seed，实机验收通过重放 ComfyUI 执行图固定 seed，观察到主要姿态相近而画面细节有差异。[SDK 与 CLI 请求格式](configuration.md#posestudio-双参考编辑) · [位置实测](../windows/README.md#0240-posestudio-参考图位置实测)

### H3 Image 参考图预算

显式指定 `model: "minimax-h3-image"`。两个提交工具的 `images.description` 给出实例张数、单路径和总预算。`images.maxItems` 是共用数组的上限。例如 Windows [九图配置](../windows/h3-image.toml)中该字段为 10，ChatR 和原版 UNI 可接收 10 张，H3 最多 9 张。九张 256×256 参考图配 1024×1024 实测 313.31 秒，配 1376×2048 实测 323.77 秒。按上传顺序从 `<Picture 1>` 编到 `<Picture 9>`，重复图也占槽。多图优先异步提交。[双图请求示例](h3-image-integration.md#沿用四个图片工具)

`image_status.status_detail.context.preset` 记录请求档位。H3 的 `image_generate` 和 `image_result` 在 PNG 之外返回相同的结构化结果。核对 `model`、`width`、`height`、`sha256`、`task_id` 和 `seed_used`。新结果的 `sampling_config` 来自派发执行图，例如下方对象。`seed` 与 `seed_used` 都用十进制字符串，旧结果缺项时不补写。

```json
{"preset":"native","sampler_class":"KSampler","sampler_name":"euler","scheduler":"simple","steps":6,"cfg":1,"denoise":1,"use_lora":false,"seed":"42"}
```

每个槽位分别计算视觉和 VAE 编码尺寸。视觉将短边缩放到 1024，VAE 将短边限制在 1024–2048，两者均保持比例并将宽高按 32 对齐。即使上传一张 256×256 的 PNG，它仍占两份 1024×1024 的编码面积。原图很窄或多次上传同一文件也会消耗预算。超过张数、单路径或总像素上限时，服务在 GPU 派发前返回 `invalid_request`，错误信息列出超限项和配置值。

例如一张 1365×2048 底图加一张 256×256 色板，`size=auto` 输出 1376×2048。可显式指定同样的尺寸复现画布。目标机和参考图数量的验证结果见[实机验收记录](mcp-rollout.md)。

### 单次调用等待出图

工具发现列出 `image_generate` 时，即可在当前实例单次调用等待出图。由宿主为每个新任务生成并保存 `request_id`。以下示例省略 `preset` 以使用部署默认档位。编辑时附上有序的 `images`。要用 ChatR 非加速版，增加 `"model": "chatr-omni", "preset": "quality"`。

```json
{
  "request_id": "4a0c1992-d590-423a-b36b-dae2ec37c60b",
  "prompt": "A blue circle on a white background",
  "wait_timeout_seconds": 180
}
```

- 入队后默认等 180 秒（3 分钟），`wait_timeout_seconds` 可设为 1–180 的整数秒。35 步编辑等耗时较长的任务可用 `image_submit`。将客户端的 MCP 调用超时和 HTTP 读取超时都设得更长，为提交与传输留出时间。
- 等待超时返回 `image_wait_timeout`、`task_id` 和最近一次观察到的 `state`，已受理任务继续执行。收到超时或连接中断时，用原任务 ID 调用 `image_status` 和 `image_result`，或用原 `request_id` 和相同生图参数重调 `image_generate`。只调整等待时长也可续等。
- 同一数据目录下，HTTP MCP 和所有 stdio 会话合计最多同时处理两个 `image_generate` 调用。参考图解码使用另外两个共享名额。`image_concurrency_limited` 表示同步名额已满，可稍后用原请求 ID 重试。后台提交和查询工具可继续使用。

## 自研框架侧

将同一检出的整个 `skills/comfy-image-mcp/` 复制到客户端的 Skill 搜索路径，保留 `references/` 与 `SKILL.md` 的相对位置。配置 Streamable HTTP 地址或 Ubuntu stdio 命令后，让 agent 从主 Skill 发现模型，再按本次工作流读取参考说明。后台跟踪和附件投递由宿主实现。[主 Skill](../skills/comfy-image-mcp/SKILL.md) · [Qwen UNI](../skills/comfy-image-mcp/references/qwen-uni.md) · [MiniMax H3 Image](../skills/comfy-image-mcp/references/h3-image.md)

1. 保存调用归属的逻辑会话 ID 和生成的 `request_id`，把用户选定的会话附件按顺序解析成 PNG 字节。模型选择图片后端、提示词、档位、尺寸及附件引用。
2. 用 MCP 客户端执行 `image_submit`。收到回执后保存 `task_id`，由框架后台用 `image_status` 观察状态；重连时恢复原 ID。提交响应丢失时沿用保存的请求 ID 和相同参数。
3. 调用 `image_result`，核对 SHA-256 并保存附件。以 `(原会话 ID, task_id)` 为唯一键写入一条完成记录。后续读取该记录时，仅把状态和可引用的附件 ID 投影给模型；需要看图或继续编辑时，再由框架加载 PNG。

[客户端示例](../examples/mcp_client.py) 使用合成图片模拟后台取图和重复写入。下列命令在 Ubuntu 包目录运行，默认使用离线替身。

```bash
uv run --locked --extra mcp python examples/mcp_client.py --state-dir "$(mktemp -d)"
```

实际客户端可用 `--url` 显式连接部署好的 MCP 入口。该命令会提交真实生图请求。用 `--model chatr-omni --preset quality` 指定 ChatR 非加速版。可重复传入 `--image` 指定有序参考图，也可传入 `--task-id` 续查已有任务。

### Novia Bot 用一次性唤醒交付图片（待接入方案）

目标是让 Novia 在原 Orca 会话受理请求后结束回合，用户稍后从手机的 **Novia → Items → 对应工作项 → Activity** 打开成图。第一版使用 Skill 编排 Orca 已有工具，由固定取图脚本处理 PNG。这是接入方的设计记录，尚待实现及手机验收。

1. **受理。** Novia 建立或复用本次请求的工作项，保存原会话、工作项 ID 和本次生成的 `request_id`，再调用 `image_submit`。把返回的 `task_id` 记入工作项。提交回执丢失时先按原 UUID 查状态。
2. **预约。** 在原 bot 会话调用 `orca automations create`，用 `--bot` 选择 Novia、`--once --by` 指定含时区的未来时间、`--item` 关联工作项。提示中携带任务 ID 和本次检查的职责。核实预约成功后结束回合。若预约失败，保留已受理任务并补约。每个任务同时只保留一个待触发的检查。
3. **续查。** 每次唤醒只调用一次 `image_status`。按 `status_detail.next_action` 决定取图、续查或保留 ID 供诊断。续查时参考 `poll_after_seconds` 和宿主的唤醒粒度。短暂连接失败时延后重查。超过宿主跟踪时限时保留原 ID，失败或过期时把原因记入工作项。单张 5 分钟是日常配置的性能门槛，任务状态以 Bridge 回执为准。
4. **交付。** `completed` 后由固定脚本调用 `image_result`，核对任务 ID 和 SHA-256，保存 PNG，仅向 bot 返回文件路径、尺寸和摘要。同一 `(原会话 ID, task_id)` 固定关联一个工作项。记下首次读取的工作项版本，查全相关 Activity（分页使用 `--after`），核对任务标记、摘要和同一条活动上的可用附件。分页期间版本有变动时从新版本重新核对。已交付则结束，仍待交付时执行 `orca bot item set <工作项 ID> --expected-version <读到的版本> --status done --comment "<任务 ID 与 SHA-256>" --file "<宿主 PNG 路径>"`。版本冲突或应答丢失均重新读取版本和相关活动，确认尚未交付且工作项仍允许完成后才按新版本重试。宿主缺少 `bots.item-set-version.v1` 时保留待交付状态，待兼容宿主恢复处理。[取图与校验示例](../examples/mcp_client.py)

验收时让原回合在受理后退出，分别验证首次唤醒已完成、需要二次唤醒、两个唤醒按同一版本并发交付，以及写入成功后断连并从原任务恢复。每个成功任务应只提交一次，手机工作项可打开一份校验通过的图片。

## 独立验收

在隔离的 Ubuntu 部署目录执行下列命令可验证 stdio 工具发现与未知任务查询。`--stdio-root` 和 `--url` 二选一。探测本身会建立 stdio 连接，依照该目录的配置启动或复用 worker。隔离验证须使用独立 `data_dir` 和测试配置。真实生图使用下文的 `--generate`，编辑还需 `--edit`。

```bash
/opt/comfybridge/.venv/bin/python /opt/comfybridge/examples/verify_image_mcp.py \
  --stdio-root /opt/comfybridge
```

只读探测会列出当前模型和档位，并检查两个提交工具的枚举是否一致。用 `--model chatr-omni --preset quality` 检查 35 步组合是否可选。获准实机验收后加 `--generate --edit`，分别用 `--model chatr-omni` 和 `--model qwen-image-2.1` 各跑 `--preset fast` 和 `--preset quality`，验证文生图和双参考编辑。省略两项验证部署默认值。H3 使用 `--model minimax-h3-image`。

[验收脚本](../examples/verify_image_mcp.py) 可从 Mac 或 Ubuntu 运行。先通过各自的管理脚本确认 Comfy MCP 健康、ComfyUI 就绪。在仓库根目录执行，将示例 IP 换成实际内网地址。

```bash
uv run --project . --locked --extra mcp python examples/verify_image_mcp.py \
  --url http://192.168.1.20:8787/mcp

uv run --project . --locked --extra mcp python examples/verify_image_mcp.py \
  --url http://192.168.1.20:8787/mcp --generate --edit --size 512x512
```

默认只发现工具、核对同步等待范围和默认值并查询一个不存在的任务。加 `--generate` 后提交一次合成文生图，再用新连接重放同一 ID、检查冲突、轮询、重复取图并校验 PNG 与 SHA-256。`--edit` 追加一次使用生成图和仓库合成色板的参考图编辑。每个任务的本地图片和回执存于临时目录，脚本退出时自动清理。服务端任务仍按各自的保留规则管理。`--wait-seconds` 调整每个任务的轮询时间。脚本把原请求 ID 打印到 stderr，超时或连接中断时应按原 ID 续查。连接 Comfy MCP 时可用示例客户端的 `--task-id`。

`verify_image_mcp.py` 只报告图片工具，不能用它判断配音功能是否启用。检查 TTS 时在目标 agent 宿主重连同一 MCP，调用 `tools/list`（宿主可能为工具名加前缀），用新的小写 UUID 调一次 `tts_status`。正常返回 `task_not_found` 即证明查询线路通了，不提交合成；工具已列出也不等同于完成真实合成或附件播放。[验证边界](tts.md#验收边界)

历次结果见[实机验收记录](mcp-rollout.md)。


## 视频工具

仅当 Omni 的 `continuation.enabled` 为真时可用[静音连续镜头](h3-motion-context.md#发现与提交)。用 `video_submit` 开始或续写，逐段审片。0.37.0 可只给参考图起拍。能力表有 `continuation.keyframes` 时可在顶层传 `keyframes: [{"frame":25,"image":"<Base64 PNG>"}]`，按本段成片从第 1 帧计数，位置不可重复。能力表公布 `continuation.last_frame` 时，每段都可在顶层用 `last_frame` 指定结束画面，可与参考图同用。续段省略首帧，只有末段设 `continuation.last_clip=true`。用 `video_finalize` 传新 `request_id`、`chain_id` 和从首段到末段的有序 `segment_ids`。成功后整链关闭。普通片省略 `continuation`。

视频工具使用 HTTP MCP。下载时将 `download_path` 拼到服务根地址，例如 `http://<Bridge-IP>:8787/api/v1/jobs/<task_id>/result`。Ubuntu stdio 继续提供图片和配音，视频可走原生 HTTP。

| 工具 | 调用方法 |
| --- | --- |
| `video_capabilities` | 传 `{}`。返回 `default_model`、`models`、`disabled_models`。按模型查看 `modes`、音轨、帧率、默认尺寸、像素上限与估时提示。 |
| `video_submit` | 传 `request_id`、`prompt` 和所选模型支持的素材字段。工具返回 `task_id`、`workflow`、`version` 与初始状态。 |
| `video_status` | 带原 `task_id` 续查，按 `status_detail` 显示阶段、耗时和预计剩余时间。 |
| `video_result` | 任务 `completed` 后传 `task_id`。工具返回生成回执的字节数、SHA-256 和 `download_path`。直接 GET 下载 MP4，Bridge 在下载时复核摘要。 |

- 启用 `minimax-h3-omni` 时，省略 `model` 走 Omni。仅启用 DWD 的实例须显式传 `model`。Windows 的 Omni 普通 8 步路线支持单首帧、单尾帧、双帧、纯参考图及部署已启用的混合参考，默认生成 32 kHz 立体声。参考图放在有序 `reference_images` 数组。Omni 请求的 `reference_images`、`reference_videos` 和 `reference_audios` 可省略或传空数组。支持的音视频参考见部署能力。
- 两步视频显式传 `model: "minimax-h3-dwd"`。传 `first_frame`、`last_frame` 或同时传两者，PNG 由宿主转为纯 Base64。独立参考素材使用部署已启用的 Omni 路线。
- DWD 的 `generate_audio` 默认 `true`，仅提供图片即可收到模型生成的 32 kHz 立体声。只有需要静音 MP4 时才传 `false`。从受理或状态回执核对实际值。改开关用新请求 ID，重复提交 0.26.0 已受理的静音请求时在原 ID 上明确传 `false`。
- 提交 Schema 展示启用模式的参数并集。Windows 普通片可传 `duration`（秒，大于 0 且最多 10）或 `frames`（整数 1–240），二选一。两项都省略时默认 124 帧。按 24 fps 向上对齐到 5 + 17k 帧，原长交付，不裁剪。5 秒交付 124 帧，10 秒交付 243 帧（10.125 秒）。用回执 `requested_frames`、`frames` 和 `duration` 核对请求和交付，按实际帧数估时。局部重拍入口关闭，省略 `mode` 和 `target_frames`。检测到 `video_capabilities` 时优先用它，旧实例缺少该工具时直接访问 `GET /api/v1/video/capabilities`。两者共用模型注册表。
- 新版 MCP 对两个模型都将空参考数组视为省略。为兼容旧版，未使用的字段直接省略。保证生成声音的 Omni 普通路线兼容显式 `generate_audio: true`，请求静音会指出该字段与模型冲突。DWD 保留独立的声音开关和默认值。
- Windows 普通视频默认按画幅生成约 480p 样片。Omni 和 DWD 都可自定义宽高，成片每帧最多 921,600 像素，例如 720×1280、960×960 或 1536×600。预设只作建议。只指定画幅时传 `aspect_ratio`。显式 `resolution` 优先，奇数边就近对偶。Bridge 保留原图、槽位和顺序。单张超过 921,600 像素、预计超过 600 秒或缺少耗时实测时只提示，继续受理。查看 `actual_resolution`、`render_resolution` 和 `warnings`。成片像素超限时转述 `details.suggested_resolution`。
- `request_id` 在当前实例的所有视频调用方之间共享，建议每条新片使用新 UUID。它用作原生幂等键，和返回的 `task_id` 分别保存。丢失受理回执时用原模型、原素材顺序和原参数重试，也可用 `GET /api/v1/jobs?request_key=...` 找回任务。历史同键有多条时，按原 `task_id` 选取。切换模型须使用新键，否则返回 `request_conflict`。
