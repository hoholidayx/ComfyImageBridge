# Qwen UNI 图片工作流

`model="qwen-image-2.1"`，省略模型也会选择 Qwen。文生图和参考图编辑使用同一组档位。默认请求不传 `preset`，这样运维切回原版后也会跟随部署设置。

| `preset` | 工作流执行方式 |
| --- | --- |
| 省略 | 使用部署默认值，当前为 ChatR 90K |
| `chatr` | 固定 ChatR 90K，8 步 Turbo LoRA 1.0，ModelSamplingFlux |
| `quality` | 原版 UNI，40 步，关闭加速 LoRA |
| `fast` | 原版 UNI，6 步，启用 Pruna 加速 LoRA |

三个档位均使用原生 KSampler、Euler/simple、CFG 1 和 denoise 1。MCP 不传 steps、cfg、negative_prompt 或权重文件名。编辑时只传有序参考图，不需要切换模型名或手动启用 MIOpen。

## 参考图与 2K 输出

- 最多 10 张有序 PNG。用 `<image1>`、`<image2>` 依次指代 `images` 中的素材。例如“保留 <image1> 中图形的外形和位置，使用 <image2> 的颜色重新填充”。第一张放底图，第二张放色板。
- 编辑时 `size="auto"` 取 `TextEncodeQwenImage21` 输出的首图尺寸。编码器默认保留比例，缩放到约 1024×1024 的像素面积，再按 32 对齐。需要长边 2K 时显式传目标画布，例如竖图 `size="1376x2048"`，并从结果读取实际宽高。
- 文生图采用显式 `seed`，省略时为 `"0"`。每个新编辑任务都会抽取随机 seed，即使传入合法 seed 也是如此。重放相同请求 ID 时沿用已保存的值，结果的 `seed_used` 是实际执行值。
