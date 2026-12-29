# ChatR Omni 和原版 Qwen UNI

文生图与编辑用同一张表。新安装省略两项时使用 ChatR fast。要固定模型就显式传 `model`。

| `model` | `preset` | 实际执行 |
| --- | --- | --- |
| `chatr-omni` | `fast` 或省略 | Turbo LoRA 1.0，8 步，CFG 1 |
| `chatr-omni` | `quality` | 关闭 Turbo，35 步，CFG 5 |
| `qwen-image-2.1` | `fast` | 原版 UNI + Pruna LoRA，6 步，CFG 1 |
| `qwen-image-2.1` | `quality` | 原版 UNI，关闭加速，40 步，CFG 1 |

原版 UNI 省略 `preset` 时使用部署选择的默认档位，查 `tools/list` 中 `preset` 的说明。

服务端固定采样器，使用原生 KSampler、simple、denoise 1。MCP 不传 steps、cfg、negative_prompt 或权重文件名。用户要 ChatR 多步版时，传 `"model":"chatr-omni","preset":"quality"`。35 步编辑建议使用 `image_submit`，同步调用默认等待 180 秒，部分编辑可能超过这个时长。超时后按原任务 ID 续查。新任务可以从 `image_status` 的 `status_detail.context` 核对模型和档位。

## 参考图与 2K 输出

- 最多 10 张有序 PNG。用 `<image1>`、`<image2>` 依次指代 `images` 中的素材。例如底图在前、色板在后时，提示词可写“保留 <image1> 中图形的外形和位置，使用 <image2> 的颜色重新填充”。
- ChatR Omni v0.2 编辑时，`size="auto"` 按首图宽高比计算画布。调整首图后，画布可能改变。需要固定画布时显式传宽高，例如竖图 `size="1376x2048"`，并从结果读取实际宽高。
- 文生图采用显式 `seed`，省略时为 `"0"`。每个新编辑任务都会抽取随机 seed，即使传入合法 seed 也是如此。重放相同请求 ID 时沿用已保存的值，结果的 `seed_used` 是实际执行值。

### 姿态参考深度图

调用方确认素材是深度图、且要用它控制人物姿态时，必须给 `image_submit` 或 `image_generate` 显式传 `"pose_control": true`，以请求启用 PoseStudio V3。Bridge 不识别图片是不是深度图，也不会把两张图自动当作姿态编辑。两张普通参考图或更多参考图都可以走普通 UNI 编辑，此时省略开关或传 `false`。

当前 PoseStudio 只支持 ChatR Omni v0.2 恰好两张参考图的编辑，`fast` 和 `quality` 均可。已知的 PNG 深度图和 PNG 人物参考图可以任意先后放进 `images`，提示词里的编号与数组顺序一致。

| 参考图顺序 | 提示词示例 |
| --- | --- |
| 深度图、人物 | 让 `<image2>` 中的人物采用 `<image1>` 深度图的姿态和镜头构图，保留 `<image2>` 的人物特征。 |
| 人物、深度图 | 让 `<image1>` 中的人物采用 `<image2>` 深度图的姿态和镜头构图，保留 `<image1>` 的人物特征。 |

0.24.0 实测中，双图的深度图放第 1 或第 2 张，`fast` 均启用 PoseStudio。同一 seed 下，两个位置都复现了样例的主要姿态，构图和手臂角度略有差异。`quality` 已实测第 2 张，也启用 PoseStudio。三图的深度图放第 2 或第 3 张时均按原顺序参与普通编辑，PoseStudio 旁路。两次三图结果的主要姿态相近，头部等细节有差异。画面观察来自一组合成素材。

普通 UNI 编辑支持 1–10 张参考图。其他 ChatR 和原版 UNI 请求会忽略 `true`。H3 Image 拒绝此值。需要更改顺序时使用新任务 ID。同一任务 ID 重试保留原开关、提示词和图片顺序。
