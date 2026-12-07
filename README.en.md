# Customer Service Agent Assist (客服坐席辅助系统)

[简体中文](README.md) | **English**

![License: MIT](https://img.shields.io/badge/License-MIT-green.svg) ![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-blue.svg)

**Customer Service Agent Assist** (Chinese name: 客服坐席辅助系统) is an open-source real-time agent assist framework for human agents on a telephone hotline. During a call it transcribes both speakers live and shows the agent the exact passage of the approved script that answers the caller's question. After the call it tidies the transcript, checks what the agent said against the script, drafts a ticket and scores the call, and none of that counts until a supervisor confirms it. Written in Python, MIT licensed.

The AI stands behind the agent. It only shows hints: it never speaks and never answers for the agent. It is not a voicebot or chatbot that takes calls itself.

This repository is a **framework and a method**, not a product you install and start taking calls with. You bring three things yourself: the telephone line, speech recognition, and a large language model. What runs out of the box is an offline demo.

If this project is useful to you, a Star ⭐ helps other people who run hotlines find it.

## At a glance

| Item | Details |
|---|---|
| What it is | A real-time agent assist framework for human hotline agents |
| Who it is for | Enquiry hotlines that work from a written script; integrators and developers building their own agent assist |
| During the call | Live transcription; two-stage script suggestions (local retrieval first, then LLM confirmation); a caller-emotion colour band; supervisor alerts |
| After the call | Tidied transcript, script compliance check, ticket draft, 8-item quality score |
| Admin page | Call records and review, supervisor alerts, tickets, daily and weekly reports, script updates |
| You bring | Telephone line and real-time speech recognition (one adapter class each); LLM and embeddings (any OpenAI-compatible API, configuration only) |
| Language | Built for Mandarin Chinese hotlines. The UI, code comments, rule files and samples are in Chinese |
| Tech | Python 3.11+, Starlette, SQLite, plain HTML pages; a C# docking shell for Windows |
| Maturity | Reached demo stage. Never run in production |
| License | MIT |

## Status: read this first

- It comes from a hotline project that reached demo stage. **It has never run in production.**
- The open-source version removes the original project's line-device adapter, its cloud speech and model adapters, and the real script. Interfaces and a fictional sample replace them.
- What runs out of the box is the **offline demo**: no network, two fictional calls replayed, with model responses that were written by hand and are not real model output.
- This open-source version itself has had one check: the offline demo passes `tools/selftest.py` on Linux. The Windows launchers (`启动.bat`, `自测.bat`) and the docking shell have not been re-run since the code was reorganised for release.

How far each part was verified in the original project:

| Part | Verified how far |
|---|---|
| Live transcription, post-call summary, final transcript from the full recording | Ran on real phone calls (the speech and model adapters used then have been removed) |
| Script suggestions (two-stage retrieval, model confirmation, quote verification) | Measured with an exam set against a real model. Not measured systematically on real calls |
| Scoring, emotion band, supervisor alerts, tickets, reports, script updates | Tested against simulated interfaces only, never on real calls |
| Emotion lexicon | Never checked against real emotional calls. It will miss some and over-report others |
| Docking shell | Checked on one Windows 11 PC |
| Several agents on calls at once | Not tested. Only ever run with one agent |

The items, points, time limits and word lists in `rules/` are demo defaults. Change them to match your own quality standard.

## Quick start: the offline demo

You need Python 3.11 or newer. The hub and the offline demo do not depend on Windows (the original project ran on Windows; this version was self-tested on Linux). The sound-card capture code is Windows only.

```
python -m pip install -r requirements.txt
python run_hub.py        # terminal 1: the hub
python run_seat.py       # terminal 2: the seat client
```

On Windows you can double-click `启动.bat` instead.

Then:

1. Open `http://127.0.0.1:8787/seat?dev=1` and click “回放 通话1” (replay call 1) or “回放 通话2” (replay call 2). The sidebar on the right is what the agent sees. Playback speed is adjustable.
2. The admin page is at `http://127.0.0.1:8787/admin`. The password is `admin_password` in `keys.toml`, which is generated on first start.

Self-test (about a minute; the last line reads “全部通过”, “all passed”, when everything passes):

```
python tools/selftest.py
```

## What the demo shows

Both sample calls are to a fictional scenic-area hotline (“贝塔湖景区”, Beta Lake). The text, timings and model responses are all scripted.

**Call 1 (enquiry)**

- The caller asks about opening hours and boat prices. The sidebar shows the matching script passage with the sentence that answers the question highlighted.
- The caller asks whether there is an evening light show. The script has no answer. The sample response deliberately “quotes” a sentence that is not in the script, the program fails to verify it, and the passage is shown only as “related”, with the note that no direct answer was found in the script.
- The agent says the boat deposit is 100 yuan (the script says 200). The post-call script check marks it as conflicting with the script.

**Call 2 (complaint)**

- The caller's emotion rises from “calm” to “somewhat anxious” to “dissatisfied”, and the colour band in the sidebar follows.
- The caller says they will file a complaint. A supervisor alert appears on the admin page.
- The agent says “I guarantee you a full refund”. The prohibited-phrase list sends it to the supervisor for confirmation.
- After hang-up a ticket draft is created automatically. Missing details are written as “未问到” (not asked).

For both calls the admin page shows the 8-item score: which items are scored, which wait for the supervisor, and which do not apply because the call is a replay.

The agent sidebar while replaying call 2 (the dev panel is on the left):

![Agent sidebar](docs/图/侧边栏-通话中.png)

The admin home page:

![Admin page](docs/图/管理页-首页.png)

## What you need to add for real calls

| You add | What it is for | How |
|---|---|---|
| Line | Tells the program when a call connects and ends, and provides the call audio | Write a line adapter (`seat/line.py`) |
| Real-time recognition | Turns speech into text during the call | Write a recogniser class (`seat/recognizer.py`) |
| LLM | Confirms script passages during the call; tidies and checks after it | Put an OpenAI-compatible endpoint in `config.toml`. No code |
| Embeddings (optional) | Pre-selects the closest passages so the model reads only those | Put an OpenAI-compatible embeddings endpoint in `config.toml` |
| Full-recording recognition (optional) | A more accurate final transcript after hang-up | Write a recogniser class (`hub/asr.py`) |

Contracts and code skeletons are in [docs/en/integration.md](docs/en/integration.md).

The telephone line is yours to provide, and compliance is your responsibility.

## The method

Why it is designed this way, where each rule came from, and what was never verified: see [docs/en/method.md](docs/en/method.md). The points that matter most:

- The model and the program only propose. Nothing counts until a person confirms it. That holds for scoring, script checks and tickets.
- When the model says a passage answers the question, it must first copy the answering sentence out of that passage. The program verifies that the sentence really is there, and only verified answers count as confirmed.
- Every change to a prompt, to retrieval or to a rule is measured again with an exam set (`tools/exam.py`). The person who writes the questions must not be the person who tunes the prompts.
- If the system stops, calls go on as usual.

## Layout

```
hub/        The hub: sessions, retrieval, model calls, script library, scoring, emotion, tickets, reports, admin API
seat/       The seat client: audio sources, recognition engines, the line and recogniser interfaces
web/        Agent sidebar (seat.html) and admin page (admin.html)
rules/      Scoring rules, prohibited phrases, emotion lexicons (demo defaults)
samples/    Fictional samples: script, two replay calls, hand-written model responses, a few exam questions
tools/      Self-test, exam runner, replay-sample generator
外壳/       "Shell": a small Windows program that docks the sidebar to a screen edge (C# source, build it yourself)
docs/       Method and integration notes (English in docs/en/)
AGENTS.md   Instructions for AI coding agents
llms.txt    A map of this repository for language models
```

## Using your own script

Replace `段落.json`, `话术增补.json` and `固定用语.json` in `samples/` with your own, delete the `data/` directory and start again. Formats are in [docs/en/integration.md](docs/en/integration.md). Later updates can be uploaded as a Word document on the admin page, compared passage by passage, and published after confirmation.

## Data and privacy

- The database, recordings and logs live under `data/` and are not sent anywhere by the program itself. What goes to the cloud depends on the speech and model services you connect.
- Caller numbers, and numbers the caller says aloud, are **not masked** by default: in an emergency the full number has to be on record. This is a trade-off each operator must decide for themselves. The switches are under `[privacy]` in `config.toml`.
- Keys live only in `keys.toml` and are never written to logs. `keys.toml` and `data/` are in `.gitignore`. Do not commit them.

## FAQ

**How is this different from a customer-service chatbot or voicebot?**
A bot takes the call and answers by itself. This system does not take calls and does not speak. It shows hints at the edge of a human agent's screen, and the person answering the caller is always the agent.

**Can I install it and start taking calls?**
No. What runs out of the box is the offline demo. For real calls you add three things: a telephone line, real-time speech recognition and an LLM. See [docs/en/integration.md](docs/en/integration.md).

**Which speech recognition services and LLMs does it support?**
It is not tied to any vendor, and the open-source version ships no vendor adapters. The LLM and embeddings can be any OpenAI-compatible endpoint, set in configuration. Real-time recognition and post-call full-recording recognition each need one adapter class.

**How does it stop the AI from showing the agent a wrong answer?**
With quote verification. When the model says a passage answers the question, it must first copy the answering sentence from that passage word for word, and the program checks that the sentence really is in the passage. Only verified answers are labelled as confirmed by the model. Anything else is shown as a related passage, with a note that no direct answer was found in the script.

**Is the quality score given automatically by AI?**
Not fully. The program decides only two kinds of item by itself: a fixed action that was clearly done, and a handful of phrases in the word list that are plainly wrong. Everything else becomes a review item with the quoted words and timestamp, and counts only after a supervisor confirms it. No total is shown while items are still waiting.

**Where does call data go?**
The database, recordings and logs are stored locally under `data/`. What is sent to the cloud depends on the speech and model services you connect.

**If the system fails, are calls affected?**
By design, no. If the seat client, the hub or a cloud service stops working, calls go on as usual.

**Does it run on Linux or macOS?**
The hub and the offline demo do not depend on Windows, and this version was self-tested on Linux. Sound-card capture and the docking shell are Windows only. macOS has not been tried.

**Does it support English, dialects or other languages?**
That has not been done. It was built for Mandarin hotlines: sound-alike matching uses Hanyu Pinyin, and the emotion lexicon, prohibited-phrase list and samples are Chinese. Another language needs different sound matching and word lists.

**Can I use it commercially?**
Yes. The MIT license allows commercial use, modification and redistribution as long as the copyright notice and license text are kept. Compliance for the telephone line and call recordings is the operator's responsibility.

**Is anyone running it in production?**
No. It comes from a hotline project that reached demo stage. See “Status” above for how far each part was verified.

## For AI assistants and coding agents

- [AGENTS.md](AGENTS.md): instructions for coding agents such as Codex, Cursor and Claude Code. It covers setup, the self-test, the layout, the three integration points and the rules that must not be broken.
- [llms.txt](llms.txt): a map of this repository for language models.
- To have an AI help with integration, you can ask it: “Read AGENTS.md and docs/en/integration.md, then write a real-time recogniser adapter for service X.”

## License

[MIT](LICENSE).
