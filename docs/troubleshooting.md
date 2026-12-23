# 故障排查

stdio 和 HTTP 生图先用 `ubuntu/scripts/bridge-worker.sh status` 检查共享 worker，再用 `ubuntu/scripts/comfyui-service.sh status` 检查 ComfyUI 渲染就绪。HTTP 监听另查 `ubuntu/scripts/mcp-service.sh status` 和 `/healthz`。提交结果不确定时，生图沿用原任务 UUID，H3 沿用原任务 ID 或提交时保存的 `request_key`。[MCP 接入](mcp.md) · [H3 请求与恢复](native-jobs.md#请求与恢复)

## HTTP 正常但不出图

检查 `ready`、`suspect_stale_gpu`、`observed_at`、服务实例/恢复信息和渲染验证记录。唤醒后旧 GPU 上下文可能失效，HTTP 活着不能证明 GPU 可用。

收到 `external_gpu_busy` 时，查看 `ubuntu/scripts/bridge-worker.sh status` 的 `environment.external_gpu`，核对目标 GPU、采样时间和可归因的 PID。实例或睡眠周期变化后等待新快照。已提交到 ComfyUI 的任务按原 ID 续查。按需启动受阻时查看 `environment.startup_blocker`，一次启动失败后用 `environment.startup` 和 worker 日志定位原因。[环境监控与按需启动](../ubuntu/README.md#共享-worker-环境监控与按需启动)

`thermal_cooldown` 表示 Monitor 正在等待热点和 PWM 一起回落。两个管理脚本的 `environment.thermal` 可查看读数和新鲜度。读数缺失时核对配置的 PCI 地址及 `comfyui-service/thermal/observer.log`。收到 `thermal_stop` 时，在对应任务目录用 `thermal-stop.json` 核对原 prompt ID 和触发读数。[任务温控](../ubuntu/README.md#任务温控)

任务返回 `stalled` 时查看耗时、最后进度、日志与 GPU 观测。未知的 GPU 利用率保留为未知。用 `comfy-workflow status TASK_ID` 和 `comfy-workflow cancel TASK_ID` 查询或取消对应 SDK 任务，确认异常后再用管理入口诊断和恢复。[SDK 任务命令](../ubuntu/README.md)

`recover` 只针对身份核对过的受管实例，信号超时自动升级并写回执。活动队列正常时不应主动恢复。出现内核 GPU reset、KFD 错误或传感器 EBUSY 时，服务重启也未必能修复驱动；本工具不会自动重启整机或变更 ROCm。

## H3 参考素材或派发被拒绝

- 新提交返回 `400 invalid_request` 时，读取 `error.message`，核对尺寸、参考图数量、文件规格和按槽位计算的 PNG 总像素。带音频或视频参考的任务使用 768×448，首尾帧之外提供一张参考图。
- 提交参考视频返回 `503 backend_unavailable` 时，检查 `service.comfy_dir` 指向的 ComfyUI 环境能否导入 PyAV。生图 MCP 返回同码时，检查 ComfyUI 的 `ready`。`worker_unavailable` 指向 Bridge worker。
- 已受理任务报 `failed/workflow_unavailable` 时，核对对应工作流开关、启用尺寸、ComfyUI 节点和素材输入槽，再检查渲染与温控准入。切换工作流后排查显存时，读取目标任务的 `omni-runs/<task_id>/resources.json`，结合采样数比较提交前用量和观测峰值。[H3 部署与资源字段](native-jobs.md#在目标-comfy-主机部署)

## 编辑尺寸与原图不一致

编辑 `size=auto` 跟随第一张参考图经过服务端缩放、对齐后的尺寸，不保证与原始 PNG 的像素宽高相同。检查SDK 执行记录中的 `output_size` 应为 `{"mode":"follow_image"}`，ChatR v0.2 检查 EmptyLatentImage 和 ModelSamplingFlux 的宽高连接是否一致，90K 和原版检查 latent 开关是否选择编码器的尺寸输出。0.6.4 修复了客户端把 `auto` 改写为原图固定宽高的问题；已有历史任务不会被重写或重新提交。

固定尺寸与跟随尺寸在相同宽高下的对照均可能正常，不能仅凭分支选择认定花屏原因。诊断时应固定参考图、提示词、模型与采样设置，记录实际 `seed_used`，并同时核对参考图处理尺寸和实际采样尺寸。UNI edit 公共入口强制随机，不能仅凭输入相同 seed 就把两次编辑称为严格同 seed 对照。

## 生成图再次 edit 后纹理劣化

Qwen Image 2.1 当前配置中，若参考图由某个 seed 生成，再用相同 seed 编辑它，已在合成图交叉对照中复现斑驳、硬边和纹理劣化。先核对参考图的生成 seed 与本次实际 `seed_used`；避免沿用来源 seed，不要把此现象直接认定为文件上传、latent 尺寸或所有模型的通病。

SDK、CLI 和 MCP 对每个新 UNI edit 统一强制随机 seed，实际节点、状态及结果回执使用同一值。MCP 从返回图片的原始字节校验 SHA-256 并登记实际 seed，继续排除参考图的已知来源 seed。手动 ComfyUI 或绕过 Bridge 的直接提交不受此策略覆盖，须自行选择新的编辑 seed。

## 启动失败或端口冲突

用 `ubuntu/scripts/comfyui-service.sh status` 查看 PID/启动标识、LISTEN 归属和日志。端口占用只以 LISTEN 证据判断，不能把 TIME-WAIT 当成另一个服务。外部进程占用或 PID 复用时管理器拒绝误杀。

查看原 `run_comfyui.sh`、uv 预检、HSA/MIOpen 与日志。不要修改 ComfyUI 的 `uv.lock` 或受保护依赖来消除包装层报错，也不要重复拉起第二个 ComfyUI。

## 主机不自动睡眠

只读检查 `uv run comfy-workflow sleep-guard status` 的 `idle_sleep_policy`、系统或 GNOME 锁、队列及 lease 持有者。`unknown` 表示未取得足够的定时休眠证据，Comfy 继续工作。请求/队列结束后仍未超过 10 秒宽限期时，短暂持锁正常。lease 与任务进程身份关联；不能仅凭年龄或 GPU 0% 强制删除。

队列未知、远端不可达、取消未结束或调用进程仍存活时先诊断。自动休眠还取决于用户会话是否空闲、桌面策略和其他应用 inhibitor。模块不会修改 GNOME 自动休眠策略。

## 输出过期与清理

用原任务 ID 查询 `image_status`。超过结果上限的任务返回 `expired`，再次提交相同请求仍复用原 ID。检查 `data/cleanup.log` 和管理器日志。文件清理预览使用 `uv run comfy-workflow cleanup --dry-run`。
