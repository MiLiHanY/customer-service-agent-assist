# AGENTS.md

Instructions for AI coding agents working in this repository. People should start with [README.md](README.md) (中文) or [README.en.md](README.en.md).

## What this repository is

客服坐席辅助系统 (Customer Service Agent Assist) is a real-time assist framework for **human** agents on a telephone hotline. During a call it transcribes both speakers and shows the agent the script passage that answers the caller. After the call it tidies the transcript, checks it against the script, drafts a ticket and scores the call. It is a framework: the telephone line, speech recognition and LLM are supplied by whoever deploys it. It has never run in production.

"Agent" in this codebase means the human hotline agent (坐席), not an AI agent.

## Setup, run, test

Python 3.11 or newer. All dependencies are pure Python.

```
python -m pip install -r requirements.txt
python tools/selftest.py
```

- `tools/selftest.py` is the test suite. It starts its own hub and seat client on port 18787 in a temporary data directory, replays the two sample calls offline, and checks the sidebar messages, the database and the admin API. It takes about a minute. It passes when the last line is `全部通过` and the exit code is 0.
- Run it after any change under `hub/`, `seat/`, `web/`, `rules/` or `samples/`. Its later checks are written against the two bundled sample calls, so if you change the samples, update the checks.
- To run the program by hand: `python run_hub.py` in one terminal, `python run_seat.py` in another, then open `http://127.0.0.1:8787/seat?dev=1`. Set the environment variable `ASSIST_NO_BROWSER=1` to stop the hub from opening a window.
- `tools/exam.py` measures script-suggestion quality against a **real** model. It needs a provider configured in `config.toml` and a key in `keys.toml`, so it cannot run offline. Do not report exam results you did not actually run.

## Layout

| Path | What is there |
|---|---|
| `hub/app.py` | Starlette app: pages, HTTP API, WebSockets for the seat client and the sidebar |
| `hub/sessions.py` | One session per call: two-stage script suggestions, quote verification, events |
| `hub/retrieval.py`, `hub/embed.py` | Stage one (local word and sound matching) and vector retrieval |
| `hub/llm.py`, `hub/prompts.py` | OpenAI-compatible client, and the prompts with the reason for each rule in comments |
| `hub/postcall.py`, `hub/asr.py` | After hang-up: tidy, script check, ticket draft; full-recording recognition interface |
| `hub/scoring.py`, `hub/quality.py`, `hub/emotion.py`, `hub/rules.py` | Scoring, review items, caller emotion, rule and word-list loading |
| `hub/scripts.py`, `hub/kb.py`, `hub/kb_pipeline.py` | Script library, versions and the script update flow |
| `hub/store.py` | All SQL (SQLite). Other modules call its methods and write no SQL themselves |
| `hub/textutil.py` | Pinyin-based sound matching, fixed-phrase matching, masking |
| `seat/agent.py`, `seat/engines.py` | Seat client and its engines (replay, live) |
| `seat/line.py`, `seat/recognizer.py` | Interfaces for the telephone line and real-time recognition |
| `web/` | `seat.html` (agent sidebar), `admin.html` (admin page), plain HTML and JavaScript, no build step |
| `rules/` | Scoring rules and word lists as JSON (demo defaults) |
| `samples/` | Fictional script, two replay calls, hand-written model responses, exam questions |
| `外壳/` | AssistBar, a C# docking shell for Windows. Built separately with `build.bat` |
| `docs/` | `方法.md` / `en/method.md` (design rationale), `接入.md` / `en/integration.md` (contracts and file formats) |

## Extension points

Vendor-specific code does not belong in `hub/` or `seat/`. Put adapters in a sibling package such as `my_adapters/` (with an empty `__init__.py`) and refer to them from `config.toml` as `"module.path:ClassName"`.

| To connect | Do this | Contract |
|---|---|---|
| Telephone line | Subclass `Line` | `seat/line.py`, config `[line] adapter` |
| Real-time speech recognition | Subclass `StreamRecognizer` | `seat/recognizer.py`, config `[asr_realtime.profiles.<name>] recognizer` |
| Post-call full-recording recognition | Subclass `FileASR` | `hub/asr.py`, config `[asr_providers.<name>] adapter` |
| LLM | Configuration only, any OpenAI-compatible `/chat/completions` | `[providers.<name>]`, then `[realtime] provider` and `[postcall] provider` |
| Embeddings | Configuration only, any OpenAI-compatible `/embeddings` | `[embedding]` |

Skeletons, file formats and the seat-to-hub event protocol are in [docs/en/integration.md](docs/en/integration.md). Read it before writing an adapter. In a recogniser's `feed()`, never wait on the network: queue the audio and send it from a separate task.

## Rules that must not be broken

1. The AI never speaks on the call and never answers for the agent. It only displays.
2. The model and the program only propose. Script checks, scores and tickets take effect only after a supervisor confirms them.
3. Quote verification stays on: a passage counts as "confirmed by the model" only if the sentence the model quoted is really in that passage. Passage numbers outside the candidates are discarded.
4. A failure of the seat client, the hub or a cloud service must not affect the call, and recording takes priority over recognition.
5. Passage ids are stable. Never renumber or reuse them.
6. Only calls with `source == 'live'` count toward agent results and reports. Replays do not.
7. Caller numbers and spoken numbers are stored unmasked by default. That is a deliberate decision explained in `config.toml` under `[privacy]`. Do not change the default.

## Conventions

- Comments, UI text, log messages, JSON keys in `samples/` and `rules/`, and several file names are Chinese. The code reads those keys and file names, so do not translate or rename them.
- Secrets live only in `keys.toml`, which is generated on first start. Never commit `keys.toml` or `data/`, never print or log keys, and never put keys in `config.toml`.
- Prompts in `hub/prompts.py` carry a comment explaining why each rule exists. When you change a prompt, keep that habit and say that the change still needs measuring with the exam set.
- `.bat` files must stay ASCII with CRLF line endings.
- Do not add dependencies unless there is no reasonable alternative. Keep `requirements.txt` pure Python.
- State what you verified and what you did not. The README lists which parts were never tested on real calls. Do not describe them as working.

## Glossary

| 中文 | English | Notes |
|---|---|---|
| 坐席 | agent | The human hotline agent |
| 来电人 | caller | |
| 中枢 | hub | The server, `hub/` |
| 坐席代理 | seat client | The program on the agent's PC, `seat/` |
| 侧边栏 | sidebar | What the agent sees, `web/seat.html` |
| 管理页 | admin page | `web/admin.html` |
| 主管 | supervisor | Confirms review items |
| 话术 | script | The approved answers the agent works from |
| 段落 | passage | One numbered piece of the script |
| 场馆 | venue | The object a passage is about; could be a product line or a branch elsewhere |
| 抄原话核对 | quote verification | |
| 诉求卡 | caller-need card | |
| 定稿 | final transcript | From full-recording recognition after hang-up |
| 整理稿 | tidied transcript | |
| 提请复核 / 复核项 | review queue / review item | |
| 固定用语 | fixed phrases | Opening (开头语) and closing (结束语) |
| 禁语 | prohibited phrases | |
| 色带 | colour band | Caller emotion indicator |
| 工单 | ticket | |
| 考题 / 开发集 / 留出集 | exam set / development set / held-out set | |
| 回放 | replay | |
| 外壳 | shell | AssistBar |
