# ChatR 90K 和原版 Qwen UNI

文生图与编辑用同一张表。新安装省略两项时使用 ChatR fast。要固定模型就显式传 `model`。

| `model` | `preset` | 实际执行 |
| --- | --- | --- |
| `chatr-omni-90k` | `fast` 或省略 | 90K + Turbo LoRA 1.0，8 步，CFG 1 |
| `chatr-omni-90k` | `quality` | 90K，关闭 Turbo，35 步，CFG 5 |
| `qwen-image-2.1` | `fast` | 原版 UNI + Pruna LoRA，6 步，CFG 1 |
| `qwen-image-2.1` | `quality` 或省略 | 原版 UNI，关闭加速，40 步，CFG 1 |

四种组合都使用原生 KSampler、Euler/simple 和 denoise 1。MCP 不传 steps、cfg、negative_prompt 或权重文件名。用户要 ChatR 多步版时，传 `"model":"chatr-omni-90k","preset":"quality"`。旧服务只列出 `chatr` 档位时没有 ChatR 35 步版。新任务可以从 `image_status` 的 `status_detail.context` 核对模型和档位。

## 参考图与 2K 输出

- 最多 10 张有序 PNG。用 `<image1>`、`<image2>` 依次指代 `images` 中的素材。例如“保留 <image1> 中图形的外形和位置，使用 <image2> 的颜色重新填充”。第一张放底图，第二张放色板。
- 编辑时 `size="auto"` 取 `TextEncodeQwenImage21` 输出的首图尺寸。编码器默认保留比例，缩放到约 1024×1024 的像素面积，再按 32 对齐。需要长边 2K 时显式传目标画布，例如竖图 `size="1376x2048"`，并从结果读取实际宽高。
- 文生图采用显式 `seed`，省略时为 `"0"`。每个新编辑任务都会抽取随机 seed，即使传入合法 seed 也是如此。重放相同请求 ID 时沿用已保存的值，结果的 `seed_used` 是实际执行值。
