# 媒体留存与日志轮转

2026-12-29 · 适用于 Windows Bridge 0.35.0、Mac mini 上的 Pi 图片 0.4.2、视频 0.5.1、语音 0.4.2。Mac mini 和 Windows 各运行一项本机维护任务，Mac Studio 单独运行同一脚本的语音日志轮转模式。需要长期保留的原件由消费端在到期前另存到自有目录。

## 审查结论

同一份素材可能同时存在于 Pi 输入快照、Bridge 任务目录、ComfyUI 输入输出和最终交付位置。旧版 Windows 只按最近 100 个图片结果淘汰，高负载时可能提前丢图，视频和执行副本仍会积累。Pi 的交付与重试依赖本地账本，按文件修改时间清空目录会破坏续取。后台进程持续追加的日志也需要独立轮转。

## 清理规则

每隔 15 分钟检查一次，不依赖 Pi 会话、模型或网络。休眠时不唤醒，恢复运行后按实际时间检查。Mac 使用已登录用户的 LaunchAgent。Windows 使用当前用户的 S4U 计划任务。七天按 168 小时计算，期满后的首次成功巡检清理。

| 对象 | 起算或放行条件 | 处理 |
| --- | --- | --- |
| Windows 图片 | 图片任务完成时间 | SQLite 中的 PNG 保留 7 天。完成落库后，下轮回收对应运行目录、上传图及 ComfyUI 副本 |
| Windows 视频 | 原生任务观测表记录的结束时间 | Omni、Omni 多参考及 DWD 的 result.mp4 保留 7 天，先清理素材、执行图和导出副本 |
| Pi 图片 | 异步交付时间，同步成功缺交付时间时取 ready 记录的更新时间 | 原图及已登记的多张结果保留 7 天。交付后下轮清理插件输入快照 |
| Pi 视频与语音 | done 且有交付时间 | MP4、WAV 保留 7 天。下轮清理输入、下载临时文件和已结束任务的试听片段 |
| TTS 分段缓存 | 全库无未释放计划、无执行者，且所有任务都已结束 | 取得 SQLite 写锁后复查，再清空可再生成的缓存。仍有试听、恢复或执行依赖时整批保留 |

服务端与 Pi 分别计时，下载和查询不续期。Bridge 到期先提交 expired、result_expired 并清空结果字段，再回收文件。中途退出后可再次巡检。保留任务号和幂等记录。Pi 保留任务历史，旧回执仍可能显示原路径，到期后无法从该路径取回原件。

**H3 Motion Context 从 0.35.0 起可用。** 维护脚本对 `h3-omni-motion-v1` 使用[独立的按链回收规则](h3-motion-context.md#motion-专用回收机制首版必做)。终态执行副本下轮回收，链内 latent 和身份参考保留至成功收尾或整链空闲过期（默认 7 天）。排队、恢复、待核实、拼接及在途取片受保护。每个 MP4 需同时满足解除链依赖和完成后满 7 天。原下载期不会因收尾而重置。启用前先更新 Windows 维护脚本并预览，复用现有周期。只处理账本登记的专用目录，不清理 Motion 实验文件。

- 仅按账本中的任务 ID、后端 ID、输出路径及预期文件名清理。跳过活动、待交付、待核实、待恢复任务和带 `.result-pinned` 的服务端目录。失败或取消只回收符合终态条件的副本。
- Mac 只处理配置中 Bot 的 `scratch/image`、`scratch/video`、`scratch/tts` 及两类已登记的历史交付路径。用户另存件、未知文件、符号链接、目录联接和多硬链接媒体不清理。Windows 不递归清空 ComfyUI 公共目录。
- 本轮覆盖 Pi 三个插件的 `background.log`、Pi Dots 的 `service.log`、Bridge 的 `bridge.log`、Windows ComfyUI 启动日志 `startup.log` 和 Studio 语音日志 `speech.log`。每次检查达到 8 MiB 时归档末尾 8 MiB，保留三份，原文件原地截断。两次检查之间可以超过阈值，复制与截断之间的并发写入可能丢失。
- SQLite 可复用空闲页，定时任务不做全库 VACUUM。任务历史、长期未决记录、会话附件、手工实验、备份和未纳入轮转的日志仍可能增长。预览沿用原插件策略。本轮未向 Ubuntu 或 NAS 安装定时任务。

## 安装与巡检

使用 Python 3.12，从仓库根执行离线测试。脚本不带 `--apply` 时仅预览。

```sh
python3 -B -m unittest discover -s tests -p test_media_retention.py
python3 -IB scripts/media_retention.py pi
python3 -IB scripts/pi_media_task.py install
python3 -IB scripts/pi_media_task.py status
```

Mac 管理器将脚本复制到 `~/Library/Application Support/ComfyBridge/`，在 `~/Library/LaunchAgents/` 注册 `local.comfybridge.pi-media-retention`。安装或登录加载即运行。维护摘要覆盖写入 `~/.pi/agent/media-retention.json`。

Studio 仅检查 `~/workspace/tts-runtime/logs/speech.log`，使用现有 TTS Python 解释器和标准库。不会启动 TTS 或 oMLX，不处理音频、锁、模型、任务数据库或其他日志。将两个 Python 脚本放在同一目录，从该目录执行以下命令。

```sh
py="$HOME/workspace/tts-runtime/.venv/bin/python"
"$py" -IB media_retention.py studio
"$py" -IB pi_media_task.py --site studio install
"$py" -IB "$HOME/Library/Application Support/ComfyBridge/pi_media_task.py" --site studio status
```

Studio 注册 `local.comfybridge.studio-media-retention`，摘要在 `~/workspace/tts-runtime/logs/media-retention.json`。管理命令须传 `--site studio`，省略时操作 Mini 的 Pi 任务。两台 Mac 都用 StartInterval=900 和 RunAtLoad。用户未登录时不会执行。

Windows 使用下列固定目录布局。先核实主机的 Bridge、ComfyUI 根目录和任务库结构，复制两个文件到现有部署的 tools 目录。下面命令在 Windows 仓库根执行。

```powershell
$tools = 'E:\ComfyBridge\tools'
New-Item -ItemType Directory -Force -Path $tools | Out-Null
Copy-Item scripts\media_retention.py, windows\media-retention.ps1 -Destination $tools
& E:\ComfyBridge\.venv\Scripts\python.exe -IB "$tools\media_retention.py" windows
& "$tools\media-retention.ps1" install
& "$tools\media-retention.ps1" run
& "$tools\media-retention.ps1" status
```

任务名为 `ComfyBridge-MediaRetention`。摘要覆盖写入 `E:\ComfyBridge\logs\media-retention.json`。确认首轮成功后，启用七天策略的 Windows 主机应在独立配置的 `[retention]` 中保持 `auto_cleanup = false`，将 `max_tasks` 提高到 `2147483647`。现有代码要求此值为正整数，该值仅用于避免 100 条提前淘汰，时间判断全部由定时任务执行。修改运行配置需在获准且队列空闲后只重启 Bridge，检查健康与结果查询。不可单独调高数量后停用定时清理。

各平台管理器均提供 install、status、run、stop、start 和 restart。run 异步触发，稍后查看 status，确认最近退出码为 0、摘要时间 at 更新、before 为 null、errors 为空。若长时间没有更新，检查主机是否休眠、Mac 用户是否登录、Python 路径和任务状态。cache_busy 表示有任务依赖，缺失结果或持续报错需按账本排查，不自动重发。

## 存量、升级与回退

单次存量清理才使用 `--before` 加 Unix 秒级截止时间，覆盖正常七天窗口。先预览，再使用相同截止时间和保护清单加 `--apply`。用可重复的 `--protect` 标记需保留的任务 UUID，跨机时分别使用本地和服务端 ID。不得把历史截止参数写入定时任务。删除不可回滚。

更改 SQLite 字段、任务阶段、工作流命名空间或输出路径时，一起更新脚本和离线夹具。测试覆盖临界期限、未交付、试听续接、受保护目录、越界链接、重复执行和日志轮转。升级脚本后重新安装并核对摘要。出现异常时用 stop 暂停维护，Windows 会禁用任务，Mac 仅卸载当前登录会话的任务，长期停用还需移出对应 plist。可恢复上一份维护脚本后重新安装。恢复旧版数量限制可能立即淘汰七天内的图片，须先评估影响。
