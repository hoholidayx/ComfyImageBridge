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
- 编辑时 `size="auto"` 按首图比例计算画布。实际尺寸由后端计算。需要长边 2K 时显式传目标画布，例如竖图 `size="1376x2048"`，并从结果读取实际宽高。
- 文生图采用显式 `seed`，省略时为 `"0"`。每个新编辑任务都会抽取随机 seed，即使传入合法 seed 也是如此。重放相同请求 ID 时沿用已保存的值，结果的 `seed_used` 是实际执行值。

### 姿态参考深度图

调用方确认素材是深度图、且要用它控制人物姿态时，必须给 `image_submit` 或 `image_generate` 显式传 `"pose_control": true`，以请求启用 PoseStudio V3。Bridge 不识别图片是不是深度图，也不会把两张图自动当作姿态编辑。两张普通参考图或更多参考图都可以走普通 UNI 编辑，此时省略开关或传 `false`。

当前 PoseStudio 只支持 ChatR Omni v0.2，恰好两张参考图，`fast` 和 `quality` 均可。将已知的 PNG 深度图和 PNG 人物参考图放进 `images`，按提示词编号指定图片角色。例如深度图排第一时，可写“让 <image2> 中的人物采用 <image1> 深度图中的姿势和镜头构图，保留 <image2> 的人物特征”。其他工作流或参考图数量会忽略 `true`。用同一任务 ID 重试时保留开关和图片顺序。
