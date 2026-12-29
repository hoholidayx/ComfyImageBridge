# MiniMax H3 Image 独立接入与验收

2026-12-29 · 0.34.0 已完成 Windows 九图实测。开发基线为 ComfyImageBridge 0.33.0（`5dae4dd9f95eab39c1ae981c270c90e7e61cac3b`）。Windows 交接时另有未提交的临时改动。各实例的可用能力以 MCP `tools/list` 和运行回执为准。

## 1. 目标与选模

将仓库已有 H3 Image adapter 整理为正式、独立可选的静态图片模型。第一版覆盖文生图和 **1–9 张有序参考图编辑**。Windows 九图配置取代此前的临时双图配置。复用现有 API、图片任务库、共享 GPU 调度、温控、状态恢复和 PNG 交付，不增加服务、工作台、LoRA 或第二套质量参数。

| 调用意图 | `model` | 选择规则 |
|---|---|---|
| 日常生成、常规编辑、细节和质感 | `chatr-omni` | 保持默认，省略模型仍走当前 ChatR 配置 |
| 明确要求原版 Qwen Image | `qwen-image-2.1` | 显式选择，沿用已有档位与种子规则 |
| 快速生成 2K 大图，或尝试与 ChatR 不同的画风 | `minimax-h3-image` | 实例启用后显式选择，原生 6 步 |

以上场景是给 Agent 的选模建议，用户指定优先。不得按提示词关键词、图片数量或全局开关暗换模型。跨模型协作时，将上一单返回的 PNG 原件作为下一单参考图，换模型或改图使用新请求 ID。H3 Image 与 H3 Omni 连续镜头 是独立需求，仅共享既有资源调度和部分模型资产。

## 2. 现场与正式源码的边界

### Windows 交接状态

以下为交接时的有效配置摘录，**不要直接复制到正式模板**。默认线路已恢复 ChatR，H3 独立入口仍启用。两个临时转发开关都已关闭。

```toml
[h3_image]
enabled = true
route_chatr = false
max_images = 2

[pony_temp]
route_chatr_t2i = false
```

- Windows 旧补丁与备份在 `E:\ComfyBridge\local-h3-alias-20261229-1048\`。发布前核对实际运行目录、服务版本、工作树差异与有效配置，不用版本号推定没有现场补丁。
- Mac mini 实验副本在 `/tmp/bridge-h3-alias-20261229/`。可参考 `live-smoke.py` 的提交、重放、查询及 PNG 校验流程。临时目录可能被清理，正式代码和测试不得依赖它。
- 本次对比 Mac 副本与基线发现，实验变化集中在 `h3_image/__init__.py`、`image_jobs/service.py`、`gateway/protocols/mcp.py` 和 `tests/h3_image/test_contract.py`。临时补丁会在计算幂等指纹后将 ChatR 改投 H3，并用正则改写图片占位符。正式版排除该转发、提示词改写、临时开关及其正向测试。现有 H3 `backend.py` 与 `graph.json` 已与 Mac 副本一致。
- 开发时重新核对远端最新提交，在最新主线增量修改。保留其他未提交工作和现场回滚材料。不要整目录覆盖，不把实验提示词、任务回执、PNG 或机器配置提交进仓库。

### 基线与接入范围

路径均相对 [src/comfy_workflow_api](../src/comfy_workflow_api/)。

| 位置 | 0.33.0 已有行为 | 正式接入要做的事 |
|---|---|---|
| [H3 限额与画布](../src/comfy_workflow_api/workflows/h3_image/__init__.py) | 默认 2 张，配置校验允许到 16 张，已有 `canvas`、`encoded_area`、`check_budget` | 沿用动态槽位及现有预算函数，Windows 候选配置设为 9 张。能力声明与校验读取实例配置，不把 9 写死到编译器。 |
| [图快照](../src/comfy_workflow_api/workflows/h3_image/graph.json) 和 [编译器](../src/comfy_workflow_api/workflows/h3_image/backend.py) | 已有加载、动态参考槽、节点预检、采样配置提取 | 保留原生图，核对 Windows 节点选项及执行历史，验证上传顺序与实际槽位。 |
| [模型注册](../src/comfy_workflow_api/workflows/image_models.py) 和 [图片执行](../src/comfy_workflow_api/workflows/image_runs.py) | 已按启用状态注册别名，SDK 记录 `sampling_config` 与 `model_config`。通用预处理会取出 `pose_control` 后再走 H3 | 保留独立选择和种子策略，明确拒绝 H3 的姿态控制请求。 |
| [请求规范化](../src/comfy_workflow_api/workflows/image_jobs/request.py) 和 [异步任务](../src/comfy_workflow_api/workflows/image_jobs/service.py) | 已做幂等、预算预检、随机种子固化及 PNG 画布核对。H3 结果返回模型名，`_collect` 尚未转交实际采样配置 | 在受理前处理不支持的要求，补齐 H3 结果元数据及恢复、重放测试。 |
| [MCP](../src/comfy_workflow_api/gateway/protocols/mcp.py) | 已在启用时动态列出 H3，共享工具的图片数组上限覆盖多模型。通用说明仍有“其他工作流忽略 pose”的口径 | 两个提交工具的模型描述、参考顺序、采样、seed、PoseStudio 例外与错误提示一致。共享 `images.maxItems` 保留所有启用模型的最大值，另写清 H3 的实例上限，不误限 ChatR/Qwen。 |

## 3. 权重与执行图

Windows 已有以下权重，根目录为 `E:\ComfyUI\models\`。沿用 ComfyUI 0.50.0、ROCm 10.2、RX 7900 XTX 24 GB，无需下载或变更运行时。

| 相对路径 | 交接大小 | 用途 |
|---|---:|---|
| `diffusion_models/minimax_h3_image_pruned_int8_convrot.safetensors` | 20.98 GB | H3 Image 扩散模型 |
| `text_encoders/qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors` | 15.69 GB | 与 H3 视频共用的文本编码器 |
| `vae/minimax_h3_image_vae_fp16.safetensors` | 1.17 GB | 图片 VAE |

`UNETLoader` 提供采样模型，`CLIPLoader(type=minimax)` 和 `VAELoader` 接入 `MiniMaxH3ImageConditioning`。conditioning 输出提供正向条件及 latent，负向沿用快照的 `ConditioningZeroOut`。之后为 `KSampler` → `VAEDecode` → `SaveImage`。固定 Euler / simple、6 步、CFG 1、denoise 1、无 LoRA。派发前按现有 `check_nodes()` 核对加载器、权重、`minimax` 类型、VAE 和动态槽位。缺失时在上传参考图和提交 ComfyUI prompt 前失败，保留 `h3_image_unavailable` 及具体诊断。

## 4. Agent 请求与结果

### 沿用四个图片工具

先查 `image_submit` 和 `image_generate` 的模型枚举。异步用 `image_submit` → `image_status` → `image_result`，同步用 `image_generate`。图片的 `request_id` 是宿主生成的小写 UUID，同时就是 `task_id`。等待超时后沿原 ID 续查。保持 stdio 与 HTTP MCP 的图片语义一致，在共用 worker 下回归图片及原生 HTTP 视频任务的排队与恢复。

以下为双参考调用示例，PNG 占位符由宿主替换为有序的原图 Base64。

```json
{
  "request_id": "11111111-1111-4111-8111-111111111111",
  "model": "minimax-h3-image",
  "prompt": "保留 <Picture 1> 中机器人的外形，使它站在 <Picture 2> 中拱门的右侧。",
  "size": "1024x1024",
  "seed": "42",
  "images": ["<第一张 PNG 的 Base64>", "<第二张 PNG 的 Base64>"]
}
```

| 输入 | 编译要求 |
|---|---|
| 不传 `images` 或传 `[]` | T2I。无参考图加载节点和图片槽位。 |
| 1 张 | I2I。`<Picture 1>` 指向 `images.image_1`。 |
| 2–9 张 | I2I。按上传顺序将第 N 张 `<Picture N>` 接到 `images.image_N`，直到 `<Picture 9>` → `images.image_9`。保留重复项，不重排、不去重。 |
| 超过实例上限 | 明确报告张数和允许值。不得截去多余图片、换模型或提交 GPU 任务。 |

- **尺寸**沿用 `size`。默认 `auto` 时 T2I 为 1024×1024，编辑按首张参考图和现有画布规则计算。支持既有画幅值及显式 `宽x高`，显式每边 64–2048 且为 32 的倍数。返回实际宽高。
- **档位**建议 H3 请求省略 `preset`。保留旧客户端传入 `fast` / `quality` 的兼容性，二者都执行原生 6 步。当前缺省的 `quality` 是请求层兼容值。实际采样为 `native`，不引入第三个可提交档位，不开放 steps、CFG、负向提示词或任意模型文件名。
- **种子与重放**沿用 MCP 的无符号 64 位十进制字符串。H3 文生图和编辑都接受显式 seed，省略时在首次受理时随机一次并持久化。相同 ID 与相同规范化请求复用原任务。相同 ID 改模型、提示词、参考顺序、尺寸、档位或 seed 返回 `request_conflict`。临时转发产生的历史任务按已存记录查取，不重新执行或伪装成正式直连任务。
- **PoseStudio** 在 MCP、异步服务及 SDK 共用的校验中，H3 的 `pose_control: true` 会在入队及上传前返回 `invalid_request`，指明字段、模型和不支持原因。省略或 `false` 正常处理。使用姿态深度图时由调用方明确选择支持的 ChatR v0.2 双图编辑并传 `true`，不自动切换。同参重放成功，改为 `true` 明确失败。历史结果保持可查，其他模型的既有旁路规则不变。

### 以执行记录为准

保留受理、状态、错误与 PNG 返回格式。受理时固定实际路由，状态上下文显示所选模型。完成后 `image_result` 和 `image_generate` 的结构化结果应一致，保留 `task_id`、`width`、`height`、`sha256`、`seed_used` 和 `model`。H3 增补实际执行回执中的 `sampling_config`，包含 `preset=native`、`sampler_class=KSampler`、`sampler_name=euler`、`scheduler=simple`、`steps=6`、`cfg=1`、`denoise=1`、`use_lora=false` 和实际 seed。与 PNG、`seed_used`、ComfyUI history 交叉核对。旧回执缺字段时不凭当前配置补写历史值。

## 5. Windows 目标配置与编码预算

以下为 [Windows 九图配置](../windows/h3-image.toml)。保留部署原有的 ChatR 默认模型及内部版本。仓库通用模板仍默认关闭 H3。移除临时键前先核实其归属，其他部署配置不随本次变更覆盖。

```toml
[h3_image]
enabled = true
max_images = 9
max_reference_pixels = 4194304
max_total_pixels = 21692416
```

先执行现有 PNG 输入校验，再按 `canvas()`、`encoded_area()` 和 `check_budget()` 计算。每张原图尺寸为 `w × h`，按短边等比缩放，两边分别按现有 32 像素规则对齐后求面积。

- 视觉编码面积 `Vᵢ = encoded_area(w, h, 1024)`，短边目标 1024。
- VAE 编码面积 `Aᵢ = encoded_area(w, h, 2048)`，短边目标为原短边限制在 1024–2048 内。
- 每张图满足 `max(Vᵢ, Aᵢ) ≤ 4,194,304`。总量满足 `输出宽 × 输出高 + Σ(Vᵢ + Aᵢ) ≤ max_total_pixels`。小图可能被放大，同图传两次也要计两次。

**只改张数无法受理 9 图。** 两条编码路径的短边至少为 1024。即使上传 9 张 256×256 小图，仅编码就需要 18,874,368 像素，已经超过原预算 12,582,912。总预算按 9 张方形小图加历史对照画布 1376×2048 计算，已经在 Windows 上出图验证。其他形状和分布的同预算组合仍可能有不同的峰值。

| 有序参考输入 | 输出画布 | 总编码像素含画布 | 提交预检 |
|---|---|---:|---|
| 9 张 256×256 | 1024×1024 | 19,922,944 | 通过 |
| 9 张 256×256 | 1376×2048 | 21,692,416 | 等于上限，通过 |
| 9 张 256×256 | 1408×2048 | 21,757,952 | 超总预算 |
| 9 张 256×256 | 2048×2048 | 23,068,672 | 超总预算 |
| 10 张 256×256 | 1024×1024 | 22,020,096 | 张数超限 |

9 张是数量上限。非方形图或大图可能在不足 9 张时就用完预算。保留旧配置的双图边界回归，两张 2048² 参考配 2048×1024 画布恰好达到原上限 12,582,912。不要将旧预算下的拒绝用例照搬到新配置。失败信息区分输入尺寸、张数、单图编码和总预算，包含触发的图片序号或画布、计算值和上限。预算预检不能生成 GPU 任务，也不能靠静默压图通过。

## 6. 实验数据与证据边界

[2026-12-02 的 RX 7900 XTX 实测](mcp-rollout.md#2026-12-02--bridge-0130-minimax-h3-image)曾完成 4、8、16 张独立 256×256 参考图编辑，输出 1376×2048。8 张耗时 170.21–172.43 秒，16 张耗时 436.99 秒。当时日常上限设为 8 张。旧实例记录能证明多图链路可行，不能代替当前 Windows 9 图显存和稳定性验收。多图优先 `image_submit` 后按 ID 续查，避免同步等待超时后重复提交。

| Windows 交接用例 | 实测耗时 |
|---|---:|
| 2048×2048 T2I 冷跑 | 21.67 秒 |
| 2048×2048 T2I 热跑 | 18.48 秒 |
| 大参考图 I2I | 56.13 秒 |
| 1024×1024 临时 MCP T2I | 12.28 秒 |
| 临时 MCP 双参考编辑 | 54.58 秒 |

大图测试整卡专用显存峰值约 23.04 GiB，共享显存约 0.32–0.34 GiB。以上为交接实测，不能推断为所有组合的上限。

计划阶段在 Mac mini 复核实验副本。两份 `alias-*.png` 均为 1024×1024，完整解码通过，字节摘要与各自回执一致，模型字段均为 `minimax-h3-image`。但脚本的 T2I 省略模型，双参考请求指定 `chatr-omni`，编辑结果还记录 `pose_control_applied=false`。因此这两条可证明临时转发出图，尚不能证明正式别名、姿态拒绝和采样元数据已验收。本次独立入口的验收数据见下节。

## 7. 开发、验收与回滚

### 离线与接口

2026-12-29 在 Mac 上以合成 PNG 和模拟 ComfyUI 验证。全套离线检查共 509 项，通过 502 项，跳过 2 项 Linux 和 5 项 Windows 原生进程、锁与监听检查。另在 Windows 隔离 Python 环境运行 32 项原生测试，全部通过。

- [x] 默认 ChatR、显式 Qwen 和显式 H3 的工具枚举与任务路由保持一致。禁用 H3 时不列出该模型，新任务返回 `model_not_found`，已完成任务仍可查取。
- [x] [H3 契约测试](../tests/h3_image/test_contract.py) 和 [MCP 测试](../tests/gateway/test_mcp_server.py) 覆盖文生图、1–9 张参考图、换序冲突、重复图、不同部署的张数与编码预算、缺权重或槽位、姿态拒绝和先验失败零上传零提交。
- [x] 模拟 HTTP MCP 中，`image_generate` 与 `image_result` 回执相同，采样来自派发图，`sampling_config.seed` 以十进制字符串传递。相同请求只执行一次。覆盖超大种子、任务库重开、重连、取图、失败和过期。用模拟服务跑通 `windows/smoke.py` 的 0、1、2、9 图场景和 `examples/verify_image_mcp.py` 的文生图与编辑。
- [x] 按 Windows 目录清单组装隔离副本，验证通用模板及合并候选节后的模型列表，检查 wheel 包含 H3 图快照。固定随机源，对比基线与改后 ChatR 90K、v0.2、原版 UNI 两档的文生图和编辑共 12 张执行图，全部一致。Omni/DWD 离线回归通过。

### Windows 实机验收（2026-12-29）

在 RX 7900 XTX 24 GiB、ComfyUI 0.50.0 既有进程上，用回环候选 Bridge 和独立任务库测试。候选禁用自行启停 ComfyUI，沿用同一套已加载环境和图。正式配置保留按需启动与一小时空闲策略。以下各单从空队列开始，时间取 Bridge 回执，含排队和校验，不含客户端轮询和取图。执行期每秒采集一次 WDDM 整卡专用和共享显存，表中为采样峰值。

| 有序参考数 | 成图尺寸 | 排队秒 | 执行秒 | 总秒 | 独显 GiB | 共享 GiB |
|---:|---|---:|---:|---:|---:|---:|
| 0 | 1024×1024 | 0.82 | 14.57 | 15.39 | 23.033 | 0.319 |
| 1 | 1024×1024 | 1.20 | 34.47 | 35.67 | 23.025 | 0.319 |
| 2 | 1024×1024 | 0.46 | 64.36 | 64.82 | 23.174 | 0.319 |
| 4 | 1024×1024 | 0.32 | 126.98 | 127.30 | 23.015 | 0.319 |
| 8 | 1024×1024 | 0.45 | 277.08 | 277.53 | 23.017 | 0.319 |
| 9 | 1024×1024 | 0.56 | 312.75 | 313.31 | 23.003 | 0.319 |
| 9 | 1376×2048 | 0.45 | 323.32 | 323.77 | 23.023 | 0.413 |

使用 256×256 的独立几何 PNG，经 HTTP MCP 显式提交，逐单核对 ComfyUI history、权重、六步参数、种子、上传原件、槽位和返回 PNG。九图两种画布均呈现九宫格，首格红圆、末格黑方。第十张、九图配 1408×2048、700×700 非法对齐和姿态开关都在建单前被拒。原 ID 同参重放及同步续取复用同一结果，原 ID 换序返回冲突。该结果仅验证本组几何素材，复杂场景仍需审图。

### 混排和换序对照

四个请求在 1 秒内提交到同一候选 Bridge。ComfyUI history 序号连续，执行期间 PID 未变。表中各项来自独立计时，四舍五入可能相差 0.01 秒。显存为各单执行期整卡采样值。

| 顺序 | 执行模型 | 排队秒 | 执行秒 | 总秒 | 独显 GiB | 共享 GiB |
|---:|---|---:|---:|---:|---:|---:|
| 1 | 省略模型，ChatR v0.2 fast 1024² | 0.96 | 17.89 | 18.86 | 17.896 | 0.329 |
| 2 | H3 Image 1024²，交换第 1、9 张 | 16.35 | 321.95 | 338.31 | 23.021 | 0.319 |
| 3 | Omni 8 步，单首帧 480² | 337.21 | 67.35 | 404.56 | 23.335 | 0.320 |
| 4 | 省略模型，ChatR v0.2 fast 1024² | 403.59 | 16.44 | 420.03 | 22.549 | 0.319 |

- 固定提示词、画布和种子，交换第 1、9 张后，执行图和上传文件只有这两个输入位置互换。黑方块移到左上，红圆移到右下，中间七格顺序保持。画面细节允许重绘。
- 两次默认请求都使用 v0.2 八步，未发生临时转发。Omni 的 480×480 MP4 全流解码通过，H.264、124 帧、24 fps，AAC 32 kHz 立体声。检查了音轨存在与解码，未试听。
- 验收脚本首次将视频状态的 `workflow` 误读为图片的 `model` 字段，随后用四个原任务号恢复查询，没有重复提交。单轮混排没有观察到共享显存持续上升。长时间连续负载、DWD 和原版 Qwen 的实机回归未包含在本次实测范围内。

### 复测步骤

1. 用固定提交构建候选包，核实加载的代码、配置、节点和权重。通过本地 MCP 与 HTTP MCP 显式指定 `minimax-h3-image`，分别生成 1024² T2I、单图及双参考 I2I。核对 PNG 完整解码、尺寸、参考顺序、实际模型与采样、seed 和幂等重放。用尺寸、张数、编码预算及 PoseStudio 非法请求核对拒绝和队列无新增。
2. 逐步验证 4、8、9 张独立参考。先用可辨识的合成图配 1024² 画布，再测 9 张配 1376×2048 的预算边界和不同画幅组合。确认节点实际提供 9 个槽位，核对每个槽位与上传内容，交换第 1、9 张检查指代及幂等冲突。记录冷、热耗时、显存和共享显存，区分接线正确与模型能否遵循全部参考。若未通过，记录可用组合和失败原因，不把 9 张宣传为已上线。
3. 真实混排 **ChatR → H3 Image → Omni 视频 → ChatR**。核实同一队列下图片与视频顺序、动态卸载与加载、共享编码器切换、首尾 ChatR 路由及产物。逐单记录排队、执行、总耗时、独显和共享显存峰值、失败原因及有无持续掉速。无需同时常驻多个权重。
4. 按项目验收矩阵回归 ChatR/Qwen 文生图与编辑、Omni/DWD 普通视频和既有 MCP 契约。确认默认 ChatR 没有被 H3 或临时 Pony 路由接管。

### 发布

- [ ] 验收通过后再排空队列、保留上一正式版本和配置、发布固定提交。核对实际版本与工作树、监听与健康、工具枚举、默认模型、历史任务和取图。回滚使用可核验的原正式包和匹配配置，保留任务库、PNG 与工作流，避免重新启用临时模型转发。
- [x] 本地已同步 [配置](configuration.md)、[MCP](mcp.md)、[图片 Skill](../skills/comfy-image-mcp/SKILL.md) 及 [H3 参考页](../skills/comfy-image-mcp/references/h3-image.md)、[Windows 部署](../windows/README.md)、[发布记录](../CHANGELOG.md) 和共享运维手册 `my_services/comfybridge/README.md`。正式发布时再补充推送、上线、实测、回退提交和配置差异。
