# 来源与许可说明

ComfyImageBridge 提供 Windows 与 Linux 的 ComfyUI 工作流调用代码和 MCP 服务。

- ComfyUI 核心、第三方自定义节点与模型权重不包含在此仓库；它们各自的许可仍适用。
- `workflows/` 保存用于本地调用的工作流 JSON 配置与来源信息，不包含模型参数。快照中的默认提示词与参考图文件名已替换为公开的几何示例。
- `examples/robot.png` 与 `palette.png` 是几何测试素材；不包含此前用户人物图片、历史生成结果或聊天记录。
- 本仓库未附加新的开源许可授权。使用、再分发或引入第三方项目时，请核对相应权利与许可；不要据此推定为 MIT 等许可。

上游项目参考：[Hermes Agent](https://github.com/NousResearch/hermes-agent)、[ComfyUI](https://github.com/Comfy-Org/ComfyUI)。uni 工作流中的模型来源随快照分发。原始模板见 [ComfyUI 工作流模板](https://github.com/Comfy-Org/workflow_templates)。

H3 Omni hybrid 的执行图来自已验收的 Ubuntu `omni-ref-official.ui.json` 与 `omni.py` 编译结果。模块清单记录两者的源哈希。发布图只保留执行所需的节点与模型文件名，提示词和参考图名使用几何示例。任务级 AMD 温控规则来自同一验收所用的 `job_thermal_guard.py`（SHA-256 `da395f380c9c107a6ba803ea9a95180559329a2fc49b4a5cfbe1b222ee15b564`）。

ChatR Omni v0.2 快照提取自 [ChatR Labs 官方工作流 d0d74a2](https://huggingface.co/chatrlabs/Qwen-Image-2.1-Uncensored-Omni-Quantized/tree/d0d74a2/omni_v0.2/ComfyUI_workflows) 的 8 步 Edit，适配 INT8 ConvRot，删除了界面布局、参考图文件名和提示词。
