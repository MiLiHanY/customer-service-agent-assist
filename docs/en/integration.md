# Integration guide

[简体中文](../接入.md) | **English**

The open-source version ships no adapters for telephone lines, speech recognition or models. This document explains how to connect your own:

1. [Line](#1-line): where the calls come from
2. [Real-time recognition](#2-real-time-recognition): speech to text during the call
3. [LLM](#3-llm): configuration only
4. [Embeddings](#4-embeddings-optional) (optional): configuration only
5. [Full-recording recognition](#5-full-recording-recognition-after-hang-up-optional) (optional)
6. [File formats for the script and samples](#6-file-formats)
7. [Events between the seat client and the hub](#7-events-between-the-seat-client-and-the-hub): read this if you want to rewrite the seat side in another language

Put your own adapters inside the program folder, next to `hub/` and `seat/`, for example in `my_adapters/` with an empty `__init__.py`. Refer to them in the configuration as `"module.path:ClassName"`, for example `"my_adapters.softphone:SoftphoneLine"`.

The skeletons below only show the shape. They have not been run.

A note on names: the program was written for Chinese hotlines, so the JSON keys in sample and rule files, the role names and some file names are Chinese. They are read by the code, so keep them exactly as written. This guide gives the meaning next to each one.

## 1. Line

The telephone line is yours to provide (a softphone, a voice gateway, a phone box, a carrier API, anything works), and compliance is your responsibility. The program needs two things from the line:

**Call state**: when a call connects and when it ends. The caller's number and the direction (inbound or outbound) are passed on if available.

**Audio**: once connected, a recording device on the PC from which this call's audio can be read.

- Chunks of about 100 ms, 16-bit signed integers, little-endian.
- Stereo is best, with the caller and the agent on separate channels. Which channel is which is set with `left_role` and `right_role` under `[asr_realtime]` in `config.toml`. With a new line, record one call first to confirm.
- With only mixed mono: the speaker cannot be determined, the three scoring items “timely response, no interrupting, hold handling” do not apply, and the stage-one script candidates shown while the caller is speaking are not produced (only the model-confirmation stage remains).

The code that reads recording devices (`seat/win_audio.py`) supports Windows only. To list the recording devices on the PC:

```
python -m seat.win_audio --list
```

On another operating system, write your own audio source modelled on `DeviceSource` in `seat/audio.py` (`open()`, `chunks()`, `stop()`, `close()`, and the attributes `kind = 'live'`, `live = True`, `rate`, `channels`), and change the line in `seat/agent.py` that creates the source.

### Adapter skeleton

```python
# my_adapters/softphone.py
import asyncio
from seat.line import Line, INCOMING, CONNECTED, ENDED


class SoftphoneLine(Line):
    async def run(self):
        while True:
            try:
                events = await connect_to_my_phone_system(self.cfg)      # yours: connect to the line's event interface
                await self.report_link(True, device='ext. 8001')
                async for e in events:
                    if e.kind == 'ringing':
                        await self.report(INCOMING, number=e.number, direction='in')
                    elif e.kind == 'answered':
                        await self.report(CONNECTED, number=e.number, direction='in', talk_id=e.id)
                    elif e.kind == 'hangup':
                        await self.report(ENDED)
            except Exception:
                pass
            await self.report_link(False)       # link lost: a call in progress is treated as hung up
            await asyncio.sleep(2)

    # Optional: implement only if the line can answer and hang up from the PC
    async def answer(self) -> bool: ...
    async def hangup(self) -> bool: ...
```

```toml
[line]
enabled = true
adapter = "my_adapters.softphone:SoftphoneLine"
audio_device = "USB Audio"      # a few characters contained in the recording device's name
sample_rate = 16000
channels = 2
asr_profile = "my_asr"          # which real-time recognition profile to use
```

On `CONNECTED` the seat client starts reading audio, sending it to recognition and recording. On `ENDED` or `IDLE` it waits for the last sentence to be finalised and then uploads the recording. There are six states: `IDLE`, `INCOMING`, `OUTGOING`, `RINGBACK`, `CONNECTED`, `ENDED`.

## 2. Real-time recognition

One recognition connection listens to one mono stream. When the left and right channels are sent separately, the engine opens two.

```python
# my_adapters/my_asr.py
from seat.recognizer import StreamRecognizer


class MyRecognizer(StreamRecognizer):
    async def start(self, timeout: float = 10) -> bool:
        # Connect. Return True when connected. Otherwise return False and put the reason in self.error
        ...

    async def feed(self, pcm: bytes):
        # One chunk of audio: 16-bit mono at the profile's sample_rate.
        # Do not wait on the network here. Reading the sound card and recording both queue behind this call,
        # so blocking here loses recorded audio. Put outgoing data on a queue and let a separate task send it.
        ...

    async def finish(self, timeout: float = 8):
        # The call ended, or the engine is switching to a new connection:
        # wait for the last sentence to be finalised, then close
        ...

    # When text is recognised, call the callback the engine gave you:
    #   await self.on_text(text, begin, end, final)
    #     text   the text of this sentence so far
    #     begin  when this sentence started (seconds since this connection started listening)
    #     end    when this sentence ended; None while it is still being spoken
    #     final  True = finalised, will not change again; False = still being spoken
    # On a problem, set self.error to a short message. When the engine sees it is not empty it closes
    # this connection, opens a new one, and resends the audio from the end of the last finalised
    # sentence (at most 4 reconnects per call).
```

```toml
[asr_realtime.profiles.my_asr]
label = "My real-time ASR · 8k"
recognizer = "my_adapters.my_asr:MyRecognizer"
model = "my-asr-model"      # only noted in the call record
sample_rate = 8000
key_name = "my_asr"         # optional: a name under [api_keys] in keys.toml
parameters = { }            # passed to the recogniser class as is (self.profile['parameters'])
```

You can try recognition without a line. Put a WAV with the same name as a sample into `samples/` (for example `通话1.wav`), choose this profile under “识别” (recognition) in the dev panel and click replay. The program sends the recording to recognition at real speed.

For the pitfalls of connecting recognition, see section 9 of [method.md](method.md).

## 3. LLM

Any OpenAI-compatible endpoint (`/chat/completions`, streaming) works. No code is needed.

`config.toml`:

```toml
[providers.my_llm]
base_url = "https://api.example.com/v1"
model = "my-model"
key_name = "my_llm"
max_tokens_param = "max_tokens"     # some APIs call it max_completion_tokens
json_mode = true                    # turn on if the API supports response_format = json_object
extra_body = { }                    # merged into the request body as is, e.g. to turn off "thinking"

[realtime]
provider = "my_llm"

[postcall]
provider = "my_llm"
```

`keys.toml`:

```toml
[api_keys]
my_llm = "……"
```

The two steps can use different models. For the live step pick one that produces its first token quickly, and turn thinking off. The post-call step is not in a hurry and can use a cheaper model.

Once configured, run the exam set first (`python tools/exam.py`) and only then connect a phone.

## 4. Embeddings (optional)

Any OpenAI-compatible `/embeddings` endpoint. Without one, live confirmation sends the whole script, which is good enough when the script is short.

```toml
[embedding]
base_url = "https://api.example.com/v1"
model = "my-embedding-model"
dimensions = 1024
key_name = "my_llm"
```

Passage vectors are computed once and stored under `data/embeddings/`. They are not recomputed while the script is unchanged.

## 5. Full-recording recognition after hang-up (optional)

```python
# my_adapters/my_file_asr.py
from pathlib import Path
from hub.asr import ASRResult, FileASR, wav_pieces


class MyFileASR(FileASR):
    async def recognise(self, path: Path, gaps=None, timeout: float = 120) -> ASRResult:
        res = ASRResult(ok=False, engine='my-file-asr')
        try:
            texts = []
            for piece in wav_pieces(path, gaps):        # stereo mixed down to mono; long audio is cut into pieces, preferably between two sentences
                texts.append(await call_my_service(piece, self._key, timeout))     # yours
            res.text = ''.join(texts)
            res.ok = bool(res.text)
        except Exception as e:
            res.error = f'{type(e).__name__}: {e}'[:160]      # do not raise on failure; write it to error
        return res
```

```toml
[postcall_asr]
provider = "my_file_asr"

[asr_providers.my_file_asr]
adapter = "my_adapters.my_file_asr:MyFileASR"
key_name = "my_asr"
```

## 6. File formats

All of these are UTF-8 JSON under `samples/`. The fictional sample that ships with the repository can be edited directly as a starting point.

### 段落.json: the script (passages)

```json
[{"id": 1, "section": "开放时间", "text": "景区几点开放？\n景区全年开放，每日 8:30 至 17:30。"}]
```

- `id` is the passage number. Never change or reuse it. Call records and review items point to the script by it.
- The first line of `text` should preferably be a question or a short heading. Retrieval counts that line twice.
- The file is loaded only when the database has no script yet. If the program has already been started, delete `data/` and start again to load a new seed. Routine updates go through “话术更新” (script update) on the admin page.

### 话术增补.json: venue labels and images

```json
{"图片段落号起点": 1000,
 "普通词": [],
 "段落": {"1": {"场馆": ["园区整体"], "事项": ["开放时间"], "条件": "", "时间范围": "",
               "疑似过期": false, "不对客说": "", "相关图片": []}},
 "图片": [{"编号": 3, "文件": "价目表.png", "类型": "价目表", "场馆": ["游船码头"],
           "文字": "……图上转写出来的文字……", "当作话术": true}]}
```

| Key | Meaning |
|---|---|
| `图片段落号起点` | Starting passage number for images |
| `普通词` | Ordinary words: two-character words that occur in venue names but are also common in everyday speech. Hearing one must not be taken to mean the caller named a venue |
| `段落` | Per-passage labels, keyed by passage number |
| `场馆` | Venue: which object the passage is about. Used to decide whether to ask a follow-up first and whether an answer is for the wrong venue. Labels that mean the site as a whole are listed in `general_venues` in `config.toml` |
| `事项` | Topic |
| `条件` | Condition |
| `时间范围` | Time range |
| `疑似过期` | Possibly outdated: the card says so, and the model offers the passage only when no other passage can answer |
| `不对客说` | Internal note shown to the agent only, not to be said to the caller |
| `相关图片` | Related images |
| `图片` | Images: text transcribed from images in the original script |
| `编号`, `文件`, `类型`, `文字` | Image number, file name, type, transcribed text |
| `当作话术` | Treat as script: when true, the image counts as a passage whose number is the starting number plus the image number. Original images go in `samples/原图/` |

The program runs without this file, but without any venue-related judgement.

### 固定用语.json: opening and closing phrases

```json
{"开头语": ["您好！贝塔湖景区，欢迎来电！", "请问有什么可以帮您？"],
 "结束语": ["您还有其它问题需要咨询吗？", "祝您生活愉快，再见！"]}
```

`开头语` is the opening and `结束语` is the closing. Each sentence counts as one action. Matching is by sound, and punctuation makes no difference.

### Replay samples and hand-written responses

- `通话N.json`: one replay sample. Generate it with `tools/make_sample_call.py` from a dialogue draft in `对话稿/`. The format is described at the top of that script.
- `模型层-录制.json`: what the model “returned” in the live step during replay. Stored by sample name and by the index of the caller's sentence (counting from 0), in the output format of the live prompt.
- `挂断后-录制.json`: what the model “returned” in the post-call step during replay, stored by sample name.
- A `.wav` or `.mp3` with the same name next to a sample is uploaded as that call's recording during replay. The dev panel plays the `.mp3`.

### Exam questions

`考题-开发集.json` (development set) and `考题-留出集.json` (held-out set):

```json
{"考题": [{"题号": "D-01", "类别": "场馆明确可直答", "问法": "你们景区早上几点开门",
           "可以接受的段落号": [1], "可以接受的图片编号": [], "是否应先追问": false,
           "依据": "段1「每日 8:30 至 17:30，17:00 停止入园」"}]}
```

| Key | Meaning |
|---|---|
| `考题` | The list of questions |
| `题号` | Question ID |
| `类别` | Category |
| `问法` | The caller's phrasing. Lines separated by a newline count as two sentences said one after the other |
| `可以接受的段落号` | Acceptable passage numbers |
| `可以接受的图片编号` | Acceptable image numbers |
| `是否应先追问` | Whether a follow-up question should come first |
| `依据` | Basis: the sentence in the script |

For a question with no answer in the script, leave both “acceptable” lists empty.

## 7. Events between the seat client and the hub

The seat client connects to `ws://<hub>/ws/agent?seat=<seat id>&token=<token>` (the token is `seat_token` in `keys.toml`) and sends JSON text frames.

Seat client → hub:

| type | Fields | Notes |
|---|---|---|
| `hello` | `seat_id`, `seat_name`, `agent_version`, `engine` | Sent first after connecting |
| `call_start` | `call_id`, `source`, `name`, `speed`, `started_at`, `engine`, `caller`, `direction`, `line_talk_id` | `source`: `live` for a real call, `replay` for a replay, `file` for a recording sent to recognition. Only `live` counts toward results and reports |
| `partial` | `call_id`, `utt_id`, `text`, `role`, `start` | A sentence still being spoken. `role`: `坐席` (agent), `来电人` (caller) or empty |
| `final` | `call_id`, `utt_id`, `text`, `role`, `start`, `end`, `engine` | A finalised sentence. `start` and `end` are seconds into the call |
| `role_fix` | `call_id`, `utt_id`, `role` | Corrects who said a sentence |
| `call_end` | `call_id`, `duration`, `asr`, `audio` | `asr` and `audio` are recognition and audio statistics and may be omitted |
| `line` | `link`, `device`, `state`, `number`, `direction` | Line state, for display in the sidebar |
| `notice` | `text` | A one-line notice for the agent |

Hub → seat client:

| type | Fields | Notes |
|---|---|---|
| `welcome` | `protocol`, `hub_version` | |
| `command` | `cmd`, `name`, `speed`, `engine` | `cmd`: `start_replay`, `stop`, `line_answer`, `line_hangup` |

Uploading the recording after hang-up: `POST /api/agent/recording?call_id=…&token=…`. The request body is the file itself, and `Content-Type` is `audio/wav` or `audio/mpeg`.
