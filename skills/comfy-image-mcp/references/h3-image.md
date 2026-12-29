# MiniMax H3 Image

快速生成 2K 大图或尝试另一种画风时，在工具枚举中确认有 `minimax-h3-image`。指定该模型，省略 `preset`。不支持深度图控姿。

## 有序参考图与 2K 输出

- 方图可传 `size: "2048x2048"`，竖图可传 `"1376x2048"`。单边最多 2048，无法直出 4K。
- 参考图按上传顺序编号。例如“保留 <Picture 1> 的茶壶造型，改用 <Picture 2> 的配色”。
- 建议 1–4 张。Windows 当前最多 9 张，其他部署看 `images` 说明。多图优先用 `image_submit`，按原任务号续查。

## 张数与编码预算

每张图片和整组素材都有像素限制。张数合规也可能超限。转述错误里的限制和建议，保留用户指定的素材与顺序。更换素材或尺寸要用新任务号。

[预算和实测](https://github.com/hoholidayx/ComfyImageBridge/blob/main/docs/h3-image-integration.md)
