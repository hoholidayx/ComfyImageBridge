# Toonflow H3 Omni 适配

在目标 Bridge 配置并验收纯图工作流的档位。然后从 Toonflow 的「设置 → 媒体模型 → 自定义供应商」导入 `adapters/h3Omni.ts` 1.7.0，填写 Bridge 地址和调用方密钥。通过 Toonflow 的官方插件工具构建并安装「首尾帧＋参考图」独立节点 `frameReferenceVideoNode` 1.4.0，最后从本地插件入口安装同仓库的 `adapters/h3OmniVideo.md`。

在独立节点选择 H3 Omni，可只接参考图，也可指定首帧或尾帧。三口至少连接一张图，参考图最多 9 张，合计最多 11 张。提示词中可用 `@` 选择参考图，重排后引用仍指向原图。选择横屏、竖屏、方形预设，或输入宽×高，留空使用 768×448。配置档位后，在各画幅的宽高及图片数范围内保留自定义偶数成片尺寸。Bridge 将超限图片按 2048 px 长边缩放，成片受 1280 px 长边和当前图片数组合约束。节点展示实际尺寸和告警，Agent 也可在 `node:getConfig` 查到。通过 `node:setConfig` 可设置 `resolution`，以宽高确定画幅并省略 `ratio`。

## 视频 API

调用 `POST /api/ai/media/generate`，设置 `mediaType` 为 `video`，`providerId` 为 `h3Omni`，`modelId` 为 `h3-omni`。随同一个任务传入工作区 `directory`、`prompt` 及素材。每个素材包含工作区内的相对 `path` 和 `mimeType`。

| 字段 | 用途 |
| --- | --- |
| `firstFrame` | 首帧 |
| `lastFrame` | 尾帧 |
| `images` | 有序参考图。提示词中的 `<Picture N>` 引用第 N 张。 |
| `resolution` | 可选。宽高支持 `x`、`X` 或 `×` 分隔。实际支持范围见 Bridge 部署配置。 |

省略 `images` 或传空数组时，适配器提交首尾帧任务。提供参考图时，Bridge 需启用 `omni.multiref_enabled`。`mode` 和 `ratio` 可以省略，成片比例由宽高决定。素材大小、幂等键和 MP4 输出见[原生任务接口](native-jobs.md)。

上述节点与适配器提供图片素材字段。带参考 WAV 或 MP4 的应用经已启用该能力的 Bridge 原生接口提交，按该接口校验素材和尺寸。[H3 音视频参考](native-jobs.md#音视频参考)

## 后续事项

- 将稳定的 Toonflow 媒体任务 ID 传给供应商。目前适配器的请求键在执行时生成，适配器的恢复入口通过已保存的 Bridge ID 或请求键续查。
- 检查 NAS 进程重启时的宿主任务加载顺序。已有 checkpoint 的任务应优先走 `resumeTask`。目前宿主可能先回到 `generateVideo`，重新生成请求键。该宿主行为作为正式启用前的后续事项。
- NAS 调试使用独立的 Toonflow 数据和 Bridge 凭据，记录实际源码版本与验收结果。
