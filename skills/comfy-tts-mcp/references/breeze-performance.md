# Breeze 2 的表演指导与行内标签

本文件服务于 Bridge 的本地 `breeze2-cpu`（Breeze 2 Q8 / audio.cpp）。BreezeBlue 有一个[官方 Agent Skill](https://docs.breezeblue.ai/skill.md)，面向需要账户/API 凭据的云端 API、SDK 和 `breeze` CLI，不是本地 GGUF 的 Skill。查过[官方 PyTorch 检出](https://github.com/breezeblue-ai/breeze-tts/tree/a43d19e718b322e1cb3b2aa66f6d37d7945f4b21)和 [Hugging Face 权重文件](https://huggingface.co/BreezeBlue/Breeze-TTS-2/tree/3e28c5151381a722f1d8661b4118c298caa77aa4)，都未发现随本地模型发布的 `SKILL.md`。可以借鉴官方的写法，不要把对白送到云端或沿用其参数。

## 给 `instruct` 写什么

像给演员说两三条能执行的指示：为什么说这句话、哪处情绪要收住或抬高、在哪句转折或强调。和对白用同一种语言；无需把角色资料、人设全塞进去。比如「开头轻声安抚，第一句后短停；最后一句把担心压住，不要哭出来」。这是**独立**的 `instruct`，不是要读的内容；不用给停顿承诺毫秒数。不添加对白、改标点或强制套公式。这个做法参考[官方表演指导](https://docs.breezeblue.ai/guides/voice-instruction-prompting)，Bridge 的参数名是 `instruct`，不是云端的 `instructions`。Bridge 不开放 CFG、参考音或云端音色库。

省略 `instruct` 得到默认读法（audio.cpp 会[用默认指导语](https://github.com/0xShug0/audio.cpp/blob/v0.9.3/src/models/breeze_tts/tokenizer_text.cpp#L87-L94)，不是完全没有任何条件）。固定 seed 便于做对照，不保证改变指导后音色或时序仍完全一致；v1 的 `voice_id` 只占位。

## 标签放在哪

本地开放权重的[公开模型卡](https://huggingface.co/BreezeBlue/Breeze-TTS-2/blob/3e28c5151381a722f1d8661b4118c298caa77aa4/README.md)列出以下 4 类发声事件作为示例，没有为本地 Q8 发布一张完整的支持表。[audio.cpp v0.9.3 的 Breeze 说明](https://github.com/0xShug0/audio.cpp/blob/v0.9.3/docs/models/breeze_tts.md)列出的语种是 `zh`、`en`。

| 事件 | 中文（ASCII 方括号） | 英语（ASCII 圆括号） |
| --- | --- | --- |
| 笑 | `[笑]` | `(laugh)` |
| 咳嗽 | `[咳嗽]` | `(cough)` |
| 清嗓 | `[清嗓子]` | `(clears throat)` |
| 叹气 | `[叹气]` | `(sigh)` |

- 精确的非语言事件用标签，整体情绪用 `instruct`。标签写在准备送进 `text` 的副本中，**不要**写进 `instruct`。仅在用户明确要标签或已给出带标签脚本时使用。保留未标注的原稿；本轮不加标签时就逐字提交。
- 本地模型卡示例把事件缀在开头，例如 `[笑] 今天终于等到你了！`。要试中间或句末，把标签放在短句的标点边界，不塞进词里。[官方托管版摆位指南](https://breezeblue.ai/blog/pair-voice-direction-with-audio-tags)有句首、句间、句末示范；在本机 Q8 上这些位置与效果需另试听，不能当逐帧时间戳或保证该标签一定触发。
- 官方托管的 `breeze-tts-2-multilingual` 另有 [34 个事件、51 种语言的完整表](https://docs.breezeblue.ai/guides/audio-tags)，可查[简中](https://docs.breezeblue.ai/guides/audio-tags#simplified-chinese-zh)与[英语](https://docs.breezeblue.ai/guides/audio-tags#english-en)的确切拼法。例如托管简中表用 `[清嗓]`，不是开放权重示例的 `[清嗓子]`；托管英语用 `(laughs)`、`(sighs)`，开放权重示例是 `(laugh)`、`(sigh)`。托管表还列 `[吸气]`、`[喘息]`、`[呻吟]` 等，**不等于本机支持全部**。也不能据此拿本地模型读 51 种语言。
- 想要可靠的停顿、气声或叹气，先试听一个短句，不堆标签。若标签被念成字、忽略、失真，或声线漂移，保留无标签版，仅用指导微调，或由后期单独处理。别把「WAV 成功生成」误报为「事件命中」。

## 三段经典对白，三种表演方向

例子只用公版作品的短摘或标明改写。每段用同一模型、同一整数 seed（例 `12345`）；每个新版本由宿主分配新 UUID。默认做 B 版；需要对照时，A 原样送下方 `text`，省略 `instruct`；B 原样送同一 `text`，另传指导。**仅当明确需要事件对照**才做 C，保留 B 的指导和 seed，只改 `text` 的副本。不要为了示范而自动替用户生成所有版本。

### 《红楼梦》第三十二回：宝玉说放心

据[程甲本「你放心」一段](https://zh.wikisource.org/zh-hans/%E7%B4%85%E6%A8%93%E5%A4%A2%EF%BC%88%E7%A8%8B%E7%94%B2%E6%9C%AC%EF%BC%89/%E4%B8%89%E5%8D%81%E4%BA%8C)作单人对白改写：

- `text`：你只管放心。我的心意，你若连这一点也不明白，那我倒真要着急了。
- `instruct`：开头轻声认真，第一句后停半拍，后半句带一点急切，最后放轻。
- 听「放心」后是否留出间隔，急切时有没有变成责备。

### 鲁迅《药》第二节：华大妈哄小栓

据[小说第二节](https://zh.wikisource.org/zh-hans/%E8%8D%AF)中华大妈的对白（如「吃下去罢，——病便好了。」）改写：

- `text`：小栓，慢慢吃，别噎着。吃完躺回去，妈在这儿守着你。
- `instruct`：压低声音，像母亲哄病中的孩子；前句温柔，后句把担心藏住。
- 听是否保留日常说话的质感，不把担心演成大哭。

### 《三国演义》第四十二回：张飞在长坂桥

[原文短摘](https://zh.wikisource.org/zh-hans/%E4%B8%89%E5%9C%8B%E6%BC%94%E7%BE%A9/%E7%AC%AC042%E5%9B%9E)，去外引号与叙述：

- `text`：我乃燕人张翼德也！谁敢与我决一死战？
- `instruct`：用短促而洪亮的舞台语气；第一句报姓名时稳住，中间停半拍，最后一问扬起来。
- 标签对照 C 的 `text`：`[笑] 我乃燕人张翼德也！谁敢与我决一死战？`。笑是对照新加的表演，不是原文。与 B 比开头有没有可辨的笑声、标签有没有被念出来、对白听不听得清。
