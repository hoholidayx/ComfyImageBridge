# ChatR Omni v0.2 和原版 Qwen UNI

文生图与编辑用同一张表。新安装省略两项时使用 ChatR fast。要固定模型就显式传 `model`。

| `model` | `preset` | 实际执行 |
| --- | --- | --- |
| `chatr-omni-90k` | `fast` 或省略 | v0.2 + Turbo LoRA 1.0，8 步，CFG 1 |
| `chatr-omni-90k` | `quality` | v0.2，关闭 Turbo，35 步，CFG 5 |
| `qwen-image-2.1` | `fast` | 原版 UNI + Pruna LoRA，6 步，CFG 1 |
| `qwen-image-2.1` | `quality` 或省略 | 原版 UNI，关闭加速，40 步，CFG 1 |

ChatR Omni v0.2 使用 er_sde/simple，原版使用 Euler/simple，均为原生 KSampler、denoise 1。MCP 不传 steps、cfg、negative_prompt 或权重文件名。用户要 ChatR 多步版时，传 `"model":"chatr-omni-90k","preset":"quality"`。35 步编辑建议使用 `image_submit`，需要同步时可设 `wait_timeout_seconds=120`。超时后按原任务 ID 续查。新任务可以从 `image_status` 的 `status_detail.context` 核对模型和档位。

## 参考图与 2K 输出

- 最多 10 张有序 PNG。用 `<image1>`、`<image2>` 依次指代 `images` 中的素材。例如“保留 <image1> 中图形的外形和位置，使用 <image2> 的颜色重新填充”。第一张放底图，第二张放色板。
- 编辑时 `size="auto"` 按首图比例计算画布。ChatR 按约 1 MP、宽高比 1:4 至 4:1、32 对齐计算，原版使用编码器输出。需要长边 2K 时显式传目标画布，例如竖图 `size="1376x2048"`，并从结果读取实际宽高。
- 文生图采用显式 `seed`，省略时为 `"0"`。每个新编辑任务都会抽取随机 seed，即使传入合法 seed 也是如此。重放相同请求 ID 时沿用已保存的值，结果的 `seed_used` 是实际执行值。
