# Toonflow H3 Omni 与 DWD 适配

在目标 Bridge 配置并验收图片引导工作流的档位。从 Toonflow 的「设置 → 媒体模型 → 自定义供应商」导入 `adapters/h3Omni.ts` 1.12.0，只填写 Bridge 地址。先升级到 Bridge 0.31.0 或更新版本，再导入新适配器。通过 Toonflow 的官方插件工具安装「首尾帧＋参考图」节点 `frameReferenceVideoNode` 1.8.0。DWD 自定义尺寸需要 Bridge 0.28.0。调用指南见 Toonflow 的 `toonflow-h3-video` Skill 1.8.0。

节点 `node:setConfig` 可传 `duration`（秒，大于 0 且最多 10）或 `frames`（整数 1–240），二选一。两项都省略时默认 124 帧。按 24 fps 向上对齐到 5 + 17k 帧，原长交付，不裁剪。5 秒交付 124 帧，10 秒交付 243 帧（10.125 秒）。传 `duration: null` 清除旧值。通过 `node:getConfig` 的 `preparation.requestedFrames`、`frames`、`duration` 核对。供应商不再发布重拍模型，关闭本地片段重拍节点，保留历史数据。

节点支持单首帧、单尾帧、双帧、纯参考图和混合参考。首尾帧各一张，独立参考图最多 9 张，合计最多 11 张。提示词中可用 `@` 选择参考图，重排后引用仍指向原图。

启用实测资源档位的 Windows Bridge 在尺寸留空时按画幅试跑约 480p。Omni 与 DWD 共用横屏 864×486、竖屏 486×864、方形 480×480 的试跑规格。可用 `node:setConfig` 传空 `resolution` 并选择 `ratio`。用户明确要求尺寸或升格时，可选预设或填宽×高。两个模型分别用自己的实测资源预算放行预设与自定义尺寸。工具按原顺序提交素材，Bridge 在任务副本中按需等比缩放。

切换到 H3 模型时，节点清除上一模型的尺寸和画幅。两个模型都可传 `16:9`、`9:16`、`1:1` 或自定义比例。Omni 在旧 Bridge 上指定画幅时，适配器会提示填写成片宽×高。能力查询失败时，任务在提交前结束并给出原因。

Windows Bridge 自 0.25.1 起，Omni 普通视频默认交付 124 帧、24 fps 的有声 MP4，包含可解码的 32 kHz 立体声 H3 生成音轨。用 `node:getGenerationStatus` 查任务和成片，用 `node:getConfig` 的 `preparation` 查实际尺寸、内部渲染调整和慢速状态。超过 180 秒标为慢速，600 秒是实测档位的准入估算上限。请求超出资源范围时，读取 Bridge 给出的触发项和建议尺寸。已受理任务按原执行流程完成。

Toonflow 的默认模型沿用 Omni，独立参考图使用 Omni 工作流。选择 `h3Omni / h3-dwd` 会路由到 `h3-dwd-fl2va-v1`，支持单首帧、单尾帧和双帧。节点的「生成音轨」默认开启，调用方也可用 `node:setConfig` 设置 `generateAudio: false`。适配器将该选项传为 Bridge 原生的 `generate_audio`。

## 视频 API

调用 `POST /api/ai/media/generate`，设置 `mediaType` 为 `video`，`providerId` 为 `h3Omni`，`modelId` 为 `h3-omni` 或 `h3-dwd`。随同一个任务传入工作区 `directory`、`prompt` 及素材。每个素材包含工作区内的相对 `path` 和 `mimeType`。

| 字段 | 用途 |
| --- | --- |
| `duration` 或 `other.frames` | 媒体 API 分别传请求秒数或请求帧数。节点工具直接用 `frames`。 |
| `firstFrame` | 首帧 |
| `generateAudio` | DWD 可选布尔值，默认开启。传 `false` 交付无音轨 MP4。 |
| `lastFrame` | 尾帧 |
| `images` | 有序参考图。提示词中的 `<Picture N>` 引用第 N 张。 |
| `resolution` | 可选。宽高支持 `x`、`X` 或 `×` 分隔。实际支持范围见 Bridge 部署配置。 |
| `ratio` | 可选。在省略 `resolution` 时指定约 480p 样片的目标画幅，如 `9:16`。省略时按素材推断。 |

Omni 省略 `images` 或传空数组时走首尾帧工作流。提供参考图时，Bridge 需启用 `omni.multiref_enabled`。DWD 请求至少提供一张首尾引导帧。显式 `resolution` 的宽高决定成片画幅。素材预算、幂等键和 MP4 输出见[原生任务接口](native-jobs.md)。

仅提供图片即可收到 H3 生成音轨。带参考 WAV 或 MP4 的应用经已启用该输入能力的 Bridge 原生接口提交。[H3 音视频参考](native-jobs.md#音视频参考)

## 后续事项

- 将稳定的 Toonflow 媒体任务 ID 传给供应商。目前适配器的请求键在执行时生成，适配器的恢复入口通过已保存的 Bridge ID 或请求键续查。
- 检查 NAS 进程重启时的宿主任务加载顺序。已有 checkpoint 的任务应优先走 `resumeTask`。宿主先进入 `generateVideo` 时会生成新的请求键。
- NAS 调试使用独立的 Toonflow 数据和测试 Bridge 地址，记录实际源码版本与验收结果。
