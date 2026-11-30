# Toonflow H3 Omni 适配

使用 Toonflow 仓库交付的 `adapters/h3Omni.ts`。在 NAS 调试实例打开「设置 → 媒体模型 → 添加供应商 → 自定义供应商」，导入文件。打开「编辑模型」填写 Bridge 地址和对应调用方的密钥。视频生成节点选择 H3 Omni，接入两张 PNG 首尾帧。适配器读取定义好的任务 HTTP 接口并把 MP4 交回 Toonflow。

## 后续事项

- 将稳定的 Toonflow 媒体任务 ID 传给供应商。目前适配器的请求键在执行时生成，适配器的恢复入口通过已保存的 Bridge ID 或请求键续查。
- 检查 NAS 进程重启时的宿主任务加载顺序。已有 checkpoint 的任务应优先走 `resumeTask`。目前宿主可能先回到 `generateVideo`，重新生成请求键。该宿主行为作为正式启用前的后续事项。
- NAS 调试使用独立的 Toonflow 数据和 Bridge 凭据，记录实际源码版本与验收结果。
