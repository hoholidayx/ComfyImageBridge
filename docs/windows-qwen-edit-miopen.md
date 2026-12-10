# Windows：Qwen Image 2.1 Edit 局部启用 MIOpen

适用：Windows ComfyUI 0.48.0 / ROCm 10.2，已实测 RX 7900 XTX（gfx1100）。Ubuntu、纯文生图、H3 Omni 工作流不换节点，继续保留 1 GiB 显存预留。

## 为什么不全局开启

同一张约 1 MP 参考、832×1248、fast 6 步，热态全局启用 MIOpen 将编辑从 37.6 秒降到 13.9 秒，主要省在参考图的视觉/文本编码：27.8→4.6 秒；采样约 7.8 秒不变。只开参考图 VAE 没有效果。相反，Omni 全局启用的冷态对照从 109 秒慢到 149 秒，主要差在参考条件处理。这些是该机实测耗时，不代表输出像素等价，也没有定位到单一 HIP 算子。

因此只在 Qwen Edit 的两个 `encode_from_tokens_scheduled` 调用期间打开 PyTorch 的 MIOpen 开关，随后用 `finally` 恢复原值。参考 VAE、采样、VAE 解码和其他工作流不切换。独立节点 ID 保证和原节点的缓存身份不同；不补丁修改 ComfyUI 源码、不全局替换共享 CLIP。此开关是进程级的，使用 ComfyUI 默认的单串行 prompt worker；不要在同一 Python 进程里并行执行多张图。MIOpen 首次读取后缓存 FIND_MODE，不能按任务改。原型的同进程 Omni→Edit→Omni 实测为 109.45 / 热 Edit 16.13 / 109.69 秒，其中首个 Edit 另行预热。

## 启用与回退

1. 排空 Bridge 和 ComfyUI 队列并停两者。用 `windows/install-qwen-edit-node.ps1 -ComfyDir <既有 ComfyUI 根目录>` 安装独立节点。
2. 在现有 Windows ComfyUI 启动脚本的 Python 命令前添加 `set "MIOPEN_FIND_MODE=2"` 与 `set "COMFYUI_ENABLE_MIOPEN="`。不要设全局 `COMFYUI_ENABLE_MIOPEN=1`。原有 Python、模型、端口、显存预留、输出目录不变。
3. 用原入口启动 ComfyUI，检查 `/system_stats`、日志中的全局 `torch.backends.cudnn.enabled = False`，及 `/object_info/ComfyBridgeTextEncodeQwenImage21MIOpen`。在 Bridge 部署配置中设置：
   ```toml
   [qwen_image]
   scoped_edit_miopen = true
   ```
   启动 Bridge，检查 `/healthz`，通过正式 MCP 验证带参考图的编辑（fast/quality 均换节点），通过原生任务接口验证 Omni。若节点未注册而配置已启用，编辑报后端错误，不静默退回；其他工作流不依赖该节点。
4. 快速回退：将 `scoped_edit_miopen` 设为 `false` 并重启 Bridge，立即使用原 Qwen 节点。完全回退：停两者，移除该独立节点目录、撤销启动脚本中两行，再用原入口启动。不动其他节点、任务库或权重。

此项是 Windows 部署显式配置；未配置的安装默认关闭。

## 2026-12-10 正式验证

在 Windows 正式 Bridge 的局域网 MCP 入口，用合成参考图执行 fast 6 步，实际图中为专用节点，冷/热 ComfyUI 执行耗时 23.62 / 14.38 秒；热态从 MCP 提交到取回 PNG 为 16.34 秒。无真实用户素材进入测试或仓库。
紧接着用正式原生任务 API 提交 Omni，110.7 秒取回经校验的 MP4（768×448、124 帧，含音轨），耗时与此前同机约 109 秒的量级一致。离线回归 440 项运行、2 项跳过；另在 Windows 验证安装脚本部署的节点与正式节点字节一致。
