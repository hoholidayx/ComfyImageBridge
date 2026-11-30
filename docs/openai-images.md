# OpenAI Images 兼容接口

Bridge 在现有 HTTP 监听上提供模型发现、Qwen UNI 文生图和参考图编辑。客户端使用可信内网 IPv4 直连，沿用 Bridge 的 Host 和 Origin 检查。接口免密，SDK 需要 API key 时填写占位值 `local`。

## 启用方式

在 Ubuntu 私有配置中启用接口，通过现有 `scripts/mcp-service.sh restart` 应用配置，用 `status` 检查监听归属和健康状态。监听地址和端口由 `mcp.host` 与 `mcp.port` 指定，随包端口为 8787。[配置说明](configuration.md) · [服务管理](mcp.md#ubuntu-部署)

```toml
[openai_images]
enabled = true
wait_timeout_seconds = 120
```

## 请求与结果

| 方法和路径 | 行为 |
| --- | --- |
| `GET /v1/models` | 返回模型列表，唯一模型为 `qwen-image-2.1`。 |
| `POST /v1/images/generations` | JSON 请求，返回一张 PNG。 |
| `POST /v1/images/edits` | multipart 请求，以 `image` 或重复的 `image[]` 上传 1–10 张有序参考图。首张是底图。 |

- `prompt` 必填，最多 8000 字符。`model` 默认 `qwen-image-2.1`，`n` 默认且仅支持 `1`。
- `size` 默认 `auto`。文生图使用 1024×1024，编辑跟随首图处理后的尺寸。支持 `宽x高`，每边为 64–2048 且为 32 的倍数，也支持 `1:1`、`2:3`、`3:2`、`3:4`、`4:3`、`9:16`、`16:9`、`21:9`。
- `quality=low` 使用 6 步加速 LoRA。省略 `quality` 或传 `auto`、`medium`、`high` 使用 40 步基础模型。两档均使用 Euler/simple，CFG 固定为 1。
- 编辑接收单帧 PNG、JPEG、WebP。请求体最多 48 MiB，单张参考图最多 20 MiB，参考图合计最多 32 MiB，每边最多 8192 像素且面积最多 3200 万像素。JPEG 和 WebP 转为 PNG 后再次校验字节数。
- 成功响应中 `created` 是任务完成时的 Unix 秒，`data[0].b64_json` 是 PNG 的 base64。可显式传入 `output_format=png`、`response_format=b64_json`、`stream=false` 或 `partial_images=0`。遮罩、远程参考图链接和其他未支持参数返回 `400`。[文生图格式](https://developers.openai.com/api/reference/resources/images/methods/generate) · [编辑格式](https://developers.openai.com/api/reference/resources/images/methods/edit)

## Python SDK

将示例 IP 替换为 Ubuntu 的内网地址。示例使用仓库中的合成参考图，并在当前目录保存结果。

```python
from base64 import b64decode
from pathlib import Path
from uuid import uuid4
from openai import OpenAI

with OpenAI(base_url="http://192.0.2.10:8787/v1", api_key="local", timeout=135, max_retries=0) as client:
    model = client.models.list().data[0].id

    generation_key = str(uuid4())
    generated = client.images.generate(
        model=model, prompt="Draw a blue square on a white background",
        size="512x512", quality="low", extra_headers={"Idempotency-Key": generation_key},
    )
    Path("generated.png").write_bytes(b64decode(generated.data[0].b64_json))

    edit_key = str(uuid4())
    with open("ubuntu/examples/robot.png", "rb") as reference:
        edited = client.images.edit(
            model=model, image=[reference], prompt="Add an orange circle next to the robot",
            extra_headers={"Idempotency-Key": edit_key},
        )
    Path("edited.png").write_bytes(b64decode(edited.data[0].b64_json))
```

## 超时与重试

Bridge 最多用 60 秒读取请求体。上传超时返回 `408 image_upload_timeout` 并关闭连接，任务尚未入队。可沿用原幂等键重传。

每个逻辑操作先生成并保存一个 `Idempotency-Key`，使用 1–128 个 ASCII 字母、数字、点、下划线或短横线。服务端以该键识别原任务。收到等待超时 `504` 或连接中断时，重发同一请求，保留原键、参数及参考图顺序，即可继续等待或取回结果。同一键改用其他参数返回 `409 request_conflict`。省略键时，每次 POST 独立受理。将客户端超时设得略大于 Bridge 的同步等待时长。

已受理的响应通过 `X-Request-Id` 返回任务 UUID。`429 image_concurrency_limited` 表示两个同步请求名额已满，`429 queue_full` 表示与 MCP 共用的任务队列已满，`503 backend_unavailable` 表示 ComfyUI 尚未就绪，`410 result_expired` 表示任务结果已达到保留上限并被回收。
