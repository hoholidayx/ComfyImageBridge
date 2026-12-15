# OpenAI Images 兼容接口

Bridge 在现有 HTTP 监听上提供模型发现、Qwen UNI 和 MiniMax H3 Image 的文生图与有序参考图编辑。客户端使用可信内网 IPv4 直连，沿用 Bridge 的 Host 和 Origin 检查。接口免密，SDK 需要 API key 时填写占位值 `local`。

## 启用方式

Windows 在 `config/windows.toml` 配置下列 openai_images 表，排空队列后通过 `bridge.ps1 restart` 生效。[Windows 部署](../windows/README.md)

在 Ubuntu 私有配置中启用接口，待队列排空，关闭 stdio 客户端，依次停止 HTTP 和共享 worker，再启动 HTTP 并重连 stdio。用两个管理脚本的 `status` 检查监听与 worker 归属。监听地址和端口由 `mcp.host` 与 `mcp.port` 指定，随包端口为 8787。[配置说明](configuration.md) · [服务管理](mcp.md#ubuntu-部署)

```toml
[openai_images]
enabled = true
wait_timeout_seconds = 300

[h3_image]
enabled = true
max_images = 2
max_reference_pixels = 4194304
max_total_pixels = 12582912
```

示例为 5 分钟的同步等待窗口，随包默认值为 120 秒。等待窗口只控制当前连接，排队和执行可以继续。

## 请求与结果

| 方法和路径 | 行为 |
| --- | --- |
| `GET /v1/models` | 返回 `chatr-omni-90k` 和 `qwen-image-2.1`，启用 H3 Image 时也返回 `minimax-h3-image`。 |
| `POST /v1/images/generations` | JSON 请求，返回一张 PNG。 |
| `POST /v1/images/edits` | multipart 请求，使用 `image` 或重复的 `image[]` 上传有序参考图。Qwen 上限 10，H3 取实例配置。 |

- `prompt` 必填，最多 8000 字符。`model` 省略时使用部署默认值，新安装为 `chatr-omni-90k`，`n` 默认且仅支持 `1`。
- `size` 默认 `auto`。文生图使用 1024×1024，Qwen 编辑跟随编码器处理后的首图。H3 编辑取首图比例，长边超过 2048 时等比缩小，然后按 32 对齐，输出每边至少 64。支持 `宽x高`，每边为 64–2048 且为 32 的倍数，也支持 `1:1`、`2:3`、`3:2`、`3:4`、`4:3`、`9:16`、`16:9`、`21:9`。
- `low` 选 fast，`medium` 或 `high` 选 quality。省略或 `auto` 按所选模型取默认档。`chatr-omni-90k` 为 8 步 Turbo（默认）或 35 步 CFG 5。`qwen-image-2.1` 为原版 6 步 Pruna 或 40 步 CFG 1（默认）。切档保留模型。[四种组合与迁移](configuration.md#uni-默认模型与回退)
- H3 Image 接受 `auto`、`low`、`medium` 和 `high`，都使用原生 KSampler 6 步、Euler/simple、CFG 1、denoise 1。编辑提示词用 `<Picture 1>`、`<Picture 2>` 指代上传顺序。Qwen 使用 `<image1>`、`<image2>`。
- 编辑接收单帧 PNG、JPEG、WebP。请求体最多 48 MiB，单张参考图最多 20 MiB，参考图合计最多 32 MiB，每边最多 8192 像素且面积最多 3200 万像素。JPEG 和 WebP 转为 PNG 后再次校验字节数。
- 成功响应中 `created` 是任务完成时的 Unix 秒，`data[0].b64_json` 是 PNG 的 base64。可显式传入 `output_format=png`、`response_format=b64_json`、`stream=false` 或 `partial_images=0`。遮罩、远程参考图链接和其他未支持参数返回 `400`。[文生图格式](https://developers.openai.com/api/reference/resources/images/methods/generate) · [编辑格式](https://developers.openai.com/api/reference/resources/images/methods/edit)

## H3 Image 参考图预算

每个槽位分别计算视觉和 VAE 编码尺寸。视觉将短边缩放到 1024，VAE 将短边限制在 1024–2048，两者均保持比例并将宽高按 32 对齐。即使上传一张 256×256 的 PNG，它仍占两份 1024×1024 的编码面积。原图很窄或多次上传同一文件也会消耗预算。超过张数、单路径或总像素上限时，服务在 GPU 派发前返回 `400 invalid_request`，错误信息列出超限项和配置值。

例如一张 1365×2048 底图加一张 256×256 色板，`size=auto` 输出 1376×2048。可显式指定同样的尺寸复现画布。目标机和参考图数量的验证结果见[实机验收记录](mcp-rollout.md)。

## Python SDK

将示例 IP 替换为 Ubuntu 的内网地址。示例使用仓库中的合成参考图，并在当前目录保存结果。

```python
from base64 import b64decode
from pathlib import Path
from uuid import uuid4
from openai import OpenAI

with OpenAI(base_url="http://192.0.2.10:8787/v1", api_key="local", timeout=320, max_retries=0) as client:
    available = {entry.id for entry in client.models.list().data}
    assert "minimax-h3-image" in available

    generation_key = str(uuid4())
    generated = client.images.generate(
        model="qwen-image-2.1", prompt="Draw a blue square on a white background",
        size="512x512", quality="low", extra_headers={"Idempotency-Key": generation_key},
    )
    Path("generated.png").write_bytes(b64decode(generated.data[0].b64_json))

    edit_key = str(uuid4())
    with (open("examples/robot.png", "rb") as reference,
          open("examples/palette.png", "rb") as palette):
        edited = client.images.edit(
            model="minimax-h3-image", image=[reference, palette], size="1376x2048",
            prompt="Keep the shapes in <Picture 1> and apply the colors from <Picture 2>.",
            extra_headers={"Idempotency-Key": edit_key},
        )
    Path("edited.png").write_bytes(b64decode(edited.data[0].b64_json))
```

## 超时与重试

Bridge 最多用 60 秒读取请求体。上传超时返回 `408 image_upload_timeout` 并关闭连接，任务尚未入队。可沿用原幂等键重传。

每个逻辑操作先生成并保存一个 `Idempotency-Key`，使用 1–128 个 ASCII 字母、数字、点、下划线或短横线。服务端以该键识别原任务。收到等待超时 `504` 或连接中断时，重发同一请求，保留原键、参数及参考图顺序，即可继续等待或取回结果。同一键改用另一模型、改变参考图顺序或更改参数返回 `409 request_conflict`。省略键时，每次 POST 独立受理。将客户端超时设得略大于 Bridge 的同步等待时长。

已受理的响应通过 `X-Request-Id` 返回任务 UUID。可用任一 MCP 传输的 `image_status`、`image_result` 按此 ID 续查和取回同一 PNG。`404 model_not_found` 表示该模型未启用或未知。`503 h3_image_unavailable` 表示 H3 节点、权重或加载器选项检查失败，worker 日志记录具体检查项。`502 output_invalid` 表示后端 PNG 文件不完整或校验失败，可用 `X-Request-Id` 查询原任务。`429 image_concurrency_limited` 表示两个同步请求名额已满，`429 queue_full` 表示与 MCP 共用的任务队列已满，`503 backend_unavailable` 表示 ComfyUI 尚未就绪，`410 result_expired` 表示任务结果已达到保留上限并被回收。

`503 external_gpu_busy` 表示共享 worker 确认目标 GPU 存在外部活动。受理后发现占用时，响应附带原 `X-Request-Id`。用该 ID 查询任务状态，仍在执行的任务可继续取回结果，未派发的任务会记录为 `failed/external_gpu_busy`。[共享 worker 环境监控](../ubuntu/README.md#共享-worker-环境监控与按需启动)

`503 thermal_stop` 表示 ComfyUI 已确认温控中断。响应附带原 `X-Request-Id`。降温等待期间，尚未派发的任务留在 Bridge 队列，并沿用原同步等待时限。[任务温控](../ubuntu/README.md#任务温控)
