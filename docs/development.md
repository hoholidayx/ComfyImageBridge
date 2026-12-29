# 开发与升级

调整任务状态、交付回执、SQLite 表或生成目录前，对照[媒体留存与日志轮转](media-retention.md)更新清理规则和离线用例。系统定时任务使用独立脚本副本，更新应用包时也要核对已安装副本。

## 本地验证

在仓库根目录运行：

```bash
uv run --project . --locked --extra mcp python scripts/check.py
```

脚本用根目录锁文件建环境，独立校验 ChatR 与原版 UNI 快照。Mac 和 Linux 运行 tests/ 与 windows/ 两组用例，Windows 仅运行 windows/ 测试，不访问 Linux 部署脚本。测试使用本机替身或回环连接，不需要 GPU、SSH 或运行中的 ComfyUI。首次重建 uv 环境可能需要下载依赖。

Linux 的 stdio 集成用例在临时部署目录启动宿主子进程、共享 worker 和回环 HTTP 监听，通过合成后端覆盖 EOF、取消、幂等重放和崩溃恢复。运行 `scripts/check.py --offline` 可使用缓存执行整套检查。Worker 进程归属与 pidfd 用例须在 Linux 上验收。

同一检出在版本号未变时可能复用已构建的 wheel。验证当前源码的非 editable 安装，可在 `uv sync --project . --locked --extra mcp --no-editable` 后加 `--reinstall-package comfy-workflow-api`，或从 `uv build --project . --wheel` 的本次产物安装。

Windows 发行包在 app 目录用独立环境运行 `python -B -m unittest discover -s windows -v`。发布清单与无 Linux 目录的安装方法见 [Windows 部署](../windows/README.md)。

真实生成属于显式验收步骤，请使用几何示例，并确认现场 ComfyUI/GPU 正常。当前打包验证不会擅自执行真实生成、唤醒、关机或重启。

## 代码位置

| 修改目标 | 位置 |
| --- | --- |
| HTTP/stdio 装配、独立 worker 与 GPU 派发 | `gateway/bootstrap.py`、`gateway/worker.py`、`gateway/dispatch.py` |
| MCP 与原生 HTTP 适配 | `gateway/protocols/` |
| 原生任务服务与 SQLite | `gateway/native/jobs.py`、`gateway/native/store.py` |
| 生图任务与 SQLite | `workflows/image_jobs/` |
| 公共图片执行与模型选择 | `workflows/image_runs.py`、`workflows/image_models.py` |
| MiniMax H3 Image 图、参考图预算和节点检查 | `workflows/h3_image/` |
| UNI 编译、seed 和结果保留 | `workflows/qwen_uni/` |
| H3 输入、runner、执行图与 MP4 校验 | `workflows/h3_omni/` |
| SDK 与 CLI | `api.py`、`cli.py` |
| 平台选择与 Windows 运行时、进程、网关、视频适配 | `platforms/__init__.py`、`platforms/windows*.py` |
| POSIX 适配 | `platforms/posix.py` |
| 运行时接口与 Ubuntu 实现 | `backend.py`、`operations/runtime.py` |
| Bridge 监听与启停 | `operations/bridge/` |
| Bridge 环境观测和 ComfyUI 生命周期规则 | `operations/environment_monitor.py` |
| ComfyUI 管理器、准入、就绪、烟测和任务温控 | `operations/comfyui/` |
| 睡眠门禁、恢复与防睡眠 | `operations/power/` |
| 硬件采样、温控条件、独立硬件告警和 SMTP | `operations/hardware/` |
| 周期清理和日志轮转 | `operations/maintenance/` |

表中 Python 模块路径从 `src/comfy_workflow_api/` 起算。`ubuntu/scripts/` 提供现有管理入口，root systemd 协调器独立安装。测试在 `tests/` 内按 `gateway/`、`qwen_uni/`、`h3_image/`、`h3_omni/` 和 `operations/` 分组，替身与合成素材加载器位于 `support/`。原检查命令会递归运行各组。依赖方向和提交时序见[架构说明](architecture.md#生图与-ubuntu-运维的边界)。

`tests/qwen_uni/test_edit_seed_policy.py` 从 SDK、CLI 和 MCP 任务入口捕获替身 `/prompt`，核对固定输入 seed 的两次编辑使用不同实际节点值、回执一致、重放不重抽，以及文生图固定 seed 不变。编辑预览在 `compile` 时独立抽取，提交时再次由执行层准备 seed。

## 后端状态适配

扩展状态采集时，在后端把执行证据映射成 `task_status.Observation`。工作线程在所属任务的 SQLite 事务中调用 `task_status.store.publish`。ComfyUI 另外核对 prompt、实例和客户端绑定。异步云适配器实现 `AsyncProvider.status(remote_id) -> RemoteStatus`，回调查找原任务后将同一类型交给 `CloudPoller.receive`。限流可返回空观测和 `retry_after_seconds`，沿用之前的观测时间。调度使用单调时钟，公开观测时间使用 UTC。供应商完成渲染后由工作流取回并校验产物，再提交原任务终态。[状态契约](task-status.md)

## 发布步骤

1. 从目标 Comfy 主机检出固定提交并按[部署步骤](native-jobs.md)构建。保持 Python 3.12 和独立 uv 环境。SDK 基础安装使用标准库，MCP 依赖放在 `mcp` 可选组。
2. 更新公共包版本和必要文档，运行根检查脚本与 `git diff --check`。获准实机验收时，Qwen 通过 MCP 分别跑 ChatR 和原版各自的 fast、quality 文生图和编辑，H3 通过原生 API 核对本次涉及的尺寸、素材接线和 MP4。记录实际部署版本和验收结果。[MCP 验收](mcp.md#独立验收) · [H3 部署与验收](native-jobs.md#在目标-comfy-主机部署) · [实机验收记录](mcp-rollout.md)
3. 发布前核对内容只包含源码、文档和合成示例，排除用户实际配置、图片、任务、模型及密钥。

工作流修改通过显式同步产生新快照；同步前先从 ComfyUI 保存工作流，再在测试环境校验新拓扑与采样通路。分发前去掉用户默认提示词和参考图名，并更新内容 hash。更换拓扑不能只复制旧 allowlist。

## 数据迁移

本次整理不迁移旧图片或历史任务。若后续需要迁移，应单独备份数据与实际配置，保持任务 ID、服务端文件命名空间及权限一致；运行中的 worker 和防休眠 lease 不能当成可直接迁移的静态文件。不要把运行态数据作为 Git 版本升级的一部分。
