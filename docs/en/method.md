# The method

[简体中文](../方法.md) | **English**

This document explains why the framework is designed the way it is. The practices and lessons come from one hotline project that reached demo stage, and the sample is small. With a different industry, script or model, measure again with your own exam set and do not treat any of this as settled. Anything that was not verified is marked as such.

Terms used here: the *agent* is the human hotline agent; the *caller* is the person phoning in; the *script* is the approved set of answers the agent works from, split into numbered *passages*; the *hub* is the server program (`hub/`); the *seat client* is the program on the agent's PC (`seat/`); the *sidebar* is what the agent sees.

## 1. Principles

1. **The AI stands behind the agent.** No bot answers first and hands over to a human. During the call the AI does not speak and does not answer for the agent. It only shows hints in the sidebar.
2. **Take no attention.** The sidebar does not change how the agent already works. Emotion is a colour band that peripheral vision can pick up. No pop-ups, no flashing, no sound.
3. **The model and the program only propose. Nothing counts until a person confirms it.** Script checks, scores and ticket drafts all go to a review queue first and take effect only when a supervisor clicks.
4. **If the system stops, calls go on as usual.** If the seat client, the hub or a cloud service fails, the call itself is unaffected. On real calls the recording takes priority over recognition: if recognition drops, the recording still finishes.
5. **State the test conditions with every conclusion.** “How this endpoint did on this recording this afternoon” is a different thing from a lower or upper bound.
6. **Keep the program on the agent's PC thin.** The logic lives in the hub. The seat side only captures audio, runs recognition and displays.

## 2. Structure and the flow of one call

```
line ─audio─▶ seat client ──text, events──▶ hub ◀── browser (admin page)
              · reads the recording device   · sessions, retrieval, rules
              · connects to live recognition · calls the model
              · records locally, uploads     · script library, database
                after hang-up
              · sidebar ◀──cards, colour band──
```

Audio does not pass through the hub. The seat client sends it straight to recognition, and the hub handles only text, events and the recording uploaded after hang-up, so an ordinary PC can serve as the hub.

One call has five steps:

| Step | When | What happens | Relies on |
|---|---|---|---|
| 1 | During the call, as people speak | Each audio channel is transcribed separately | Real-time recognition |
| 2 | While the caller is speaking | Local retrieval proposes candidate passages | Word and sound matching, no model call |
| 3 | When the caller finishes a sentence that looks like a question | The model confirms among the candidates and updates the caller-need card | Vector retrieval plus an LLM |
| 4 | After hang-up | The full recording is recognised again to produce the final transcript | Full-recording recognition (optional) |
| 5 | After hang-up | Tidied transcript, script check, ticket draft, scoring | An LLM plus rules |

## 3. Script suggestions during the call

### 3.1 Why two stages

Once the caller stops talking the agent usually starts very soon, often within a second or two. Model confirmation takes seconds. By the time it returns, the agent is probably already answering. So:

- **Stage one** searches while the caller is still talking and calls no model. A result is shown only after it has come back the same twice in a row, to avoid flicker.
- **Stage two** asks the model to confirm after the sentence ends. The confirmed passage is pinned to the top.

Stage one matches on words and on sound, so a homophone error from the recogniser (“开园”, park opening, heard as “开源”, open source) still matches. It does badly on colloquial phrasing (“啥时候开门”, roughly “when d'you open”), so its threshold is set high. Showing nothing is preferred to showing something wrong.

### 3.2 Stage two shows the model only the candidates

Sending the whole script with every request makes the model slow to start. Picking the closest passages with vector retrieval first, and showing the model only those, shortened the wait for the first token noticeably.

Vector retrieval finds what means the same; word retrieval finds what reads the same. Each misses things the other finds, so both result sets are sent, plus the passages already shown during this call.

Some details:

- The query for vector retrieval is not only the latest sentence. It also carries up to two earlier caller sentences from the previous half minute. A caller who first says “I'm a local” and then asks “any discounts?” would not get the local-resident discount from the second sentence alone.
- At most one request is in flight per call at any moment. A new sentence waits behind it, and only the newest waiting sentence is kept. Nothing piles up, and nothing arrives out of order.
- If the model names a passage that was not among the candidates, it is discarded.

### 3.3 Quote verification

This is the most important rule. The problem had two sides:

- Agent feedback: with many cards on screen it gets confusing. They cannot tell which one to read or which one is right.
- What the exam set exposed: when the script has no answer, the model offers the most related passage as if it were the answer, and the card still says “confirmed by the model”.

The fix: make the model first copy, word for word, the sentence in that passage that answers the question, and only then give the passage number. The program checks that the sentence really is in that passage.

- Only a verified answer counts as “confirmed by the model”. The card highlights the sentence and the agent reads it out.
- With no quote, or a quote that does not match, the passage is shown only as “related”, with the note that no direct answer was found in the script.
- If the caller named venue A and the passage belongs to venue B, it does not count as confirmed either.

On the exam set this rule clearly increased the number of questions answered correctly, and the check did not reject correct passages.

Known issue: with tables such as price lists, the model copies the wrong row or joins two rows. The prompt now says to copy the row the caller asked about. That change has not been measured.

### 3.4 Ask first when the venue is unclear

The same question (child tickets, deposits, opening hours) has different answers at different venues. Script passages often carry only a section heading and do not say which venue they belong to, so each passage is given a venue label (`话术增补.json`). “Venue” is the name that fit a scenic area. In another industry it could be a product line, a branch or a plan.

A single prompt line saying “ask first if the venue is unclear” worked badly. The model treated the follow-up as a confirmation by repetition: the caller had plainly named the attraction and it still asked “do you mean X?”. Unnecessary questions far outnumbered necessary ones.

Now the program is the gatekeeper:

- The model wants to ask, but the caller has already named a venue, or the passages are about the site as a whole: the question is not adopted.
- The model does not ask, but the passages it gave belong to one specific venue and the caller has named none: the program asks on its behalf.

### 3.5 Other lessons

- **No sentence-by-sentence live corrections.** Having the model tell the agent “that was wrong” after each sentence was tried. There were too many false alarms.
- **A passage already shown may be shown again.** An earlier rule said not to repeat passages already shown. When the answer was in one of those, the model switched to an unrelated passage.
- **Cards come in three layers.** The answer to the current question sits on top. Related but unconfirmed passages collapse into one line. Earlier passages are folded away by default.

## 4. After hang-up

### 4.1 The final transcript

Live recognition has to be fast and gives up accuracy for it. After hang-up there is no hurry, so the full recording is recognised again. That text is more accurate, and quality review is based on it.

The final transcript is aligned sentence by sentence with the live transcript by sound, which gives a final version of each sentence. Where the two differ a lot, the review screen says to listen again before judging.

### 4.2 Tidying and the script check

The model receives the transcript and the whole script and returns a tidied transcript, the caller's request, an item-by-item script check (consistent, beyond the script, conflicting with the script), a ticket draft and a recap.

Lessons:

- **The model puts words in the agent's mouth.** The tidied transcript gains script phrases the agent never said. So the program compares the tidied transcript with the recognition output sentence by sentence and marks any sentence with no counterpart separately. It is not treated as something the agent said.
- **Opening and closing phrases are not left to the model.** It will judge an unsaid phrase as said. The program matches the fixed phrases by sound instead.
- **Do not put withdrawn script passages in the prompt.** A line saying “these must not be used as a basis” does not work.

## 5. Scoring

Eight items, 100 points: opening phrase 10, closing phrase 10, consistency with the script 30, timely response 10, no interrupting 10, service language 15, calming the caller 10, hold handling 5. These are demo defaults. They all live in `rules/打分规则.json`. Change them to match your own quality standard.

How it works:

- The program decides only two kinds of item by itself: a fixed action that was done (both transcripts match clearly), and a few phrases in the word list that are plainly wrong. Everything else becomes a review item with the quoted words and the time, waiting for the supervisor to confirm.
- Each item has one of four states: scored, awaiting supervisor confirmation, not scored for lack of evidence, no applicable opportunity.
- No total is shown while any item is awaiting confirmation or lacks evidence. Once all are settled, the total is scaled to 100 over the points that actually applied.
- Scores are not stored. They are recomputed each time from the base result plus the review decisions, so the score changes with every supervisor click.
- Timely response, no interrupting and hold handling depend on when each person was speaking, so they can be scored only on real calls with separate left and right channels.
- Replays and drills do not count toward an agent's results or the reports.

All of this was tested against simulated interfaces only and never on real calls.

## 6. Emotion and alerts

Only the caller is tracked, at four levels: calm, somewhat anxious, dissatisfied, strongly emotional. A lexicon drives a state machine:

- At most one level up per turn, and at least 3 seconds between two rises. A first harsh phrase goes only to yellow. More evidence is needed to go higher.
- After 45 seconds without a change, if the caller has said two calm sentences and nothing new that is negative, the level drops by one.
- Mentions of injury, calling the police, complaints or asking for a manager go separately to supervisor alerts. They are independent of the emotion level and do not disturb the agent.

The main lexicon is precise but narrow, and it misses many common ways of sounding angry or anxious, so a supplementary lexicon was added (`情绪词表-补充.json`). It recognises more and also brings a small number of false alarms.

This part was never verified against real emotional calls.

## 7. Measuring with an exam set

This is the most important tool in the whole method (`tools/exam.py`). Run it after every change to a prompt, to retrieval or to a verification rule.

**Writing the questions**

- They are written independently, from the original script, by someone who does not tune the prompts (or by a different model). If the same person writes and tunes, the scores come out too high.
- Each question states: the phrasing, the acceptable passages, whether a follow-up question should come first, and the basis (the sentence in the script).
- Six categories: venue clear and directly answerable; caller changes their mind midway; question split over two sentences; answer only in an image; venue unclear so a follow-up is needed; no answer in the script.
- Make two sets. The development set is for seeing what went wrong and changing prompts. For the held-out set only the score is looked at, and the person tuning never sees its questions or answers.

**Judging**

Each question goes through the same pipeline as a real call, and what counts is what is in front of the agent afterwards: correct, wrong passage given, should have asked but did not, asked unnecessarily, nothing given, or interface error. The number that matters most is “wrong passage” plus “should have asked but did not”, because those two make the agent say something wrong.

**What using it taught**

- Judge a change by the exam set, not by impression. The follow-up rules and quote verification in section 3 were both added after the exam set exposed a problem.
- The hardest category is “no answer in the script”: the model tends to offer the most related passage. A stronger model did not solve it. Quote verification did.
- Exam results produced by simulating the model yourself cannot be trusted. They look much better than results on the real endpoint. Run the exam against the real endpoint.

## 8. Script updates

- Passage numbers are stable. A passage with a few changed words keeps its number, only new passages get new numbers, and a removed passage keeps its record and its number is never reused. Call records and review items point to the script by passage number.
- An uploaded document is first compared passage by passage, and it is published only after the supervisor confirms each change. Passages where a number changed are listed first.
- Passages missing from the new document are kept by default (they may have been withdrawn, or the document may be incomplete). A passage is withdrawn only when the supervisor says so.
- Nothing is published while an agent is on a call. An old call still shows the script version that was current at the time.
- After publishing, the agent side shows what changed this time. Where scripts spread as files, an agent holding an outdated version is a more basic problem than slow lookup.

Not done: venue labels for new passages, and transcription of new images.

## 9. Pitfalls when connecting recognition and models

**Real-time recognition**

- Shorten the end-of-sentence pause. Defaults are often above 1 second, which joins a question and its answer into one long sentence, and the script lookup waits for that sentence to end. Set it to about 500 ms.
- A connection can die silently: no error, no disconnect, it just stops responding. Probe it on a timer, reconnect at once when that happens, and resend the audio from the end of the last finalised sentence to the new connection.
- Sending audio into a dead connection blocks. Queue the audio and let a separate task send it, so that reading the sound card and recording are never held up.
- Send the left and right channels as two streams and decide the speaker by channel. That is more reliable than separating speakers afterwards. With a new line, record one call first to confirm which channel is which.
- The two streams produce text independently, and a short sentence spoken later often arrives before a long sentence spoken earlier, by as much as several seconds. Wherever order matters, use the time speech started, not the arrival order.

**LLM**

- What matters for live confirmation is how long the first token takes, not tokens per second. Ask for only thirty to forty characters back per request.
- Keep connections open for reuse. After the end marker, read the rest of the response to the end, or the connection is closed and the next sentence pays for a new handshake.
- Set a first-byte limit: if nothing has started coming back 4 seconds after sending, treat the connection as dead and resend on a new one.
- Open the connection when the phone rings.
- The same model can have very different latency at different service endpoints. A measured latency describes only that endpoint in that period.

**Cost**

- Put the script at the very start of the prompt, identical character for character within one version. Where the API supports caching, that saves most of the input cost. Check your bill to confirm caching is working.
- The post-call step sends the whole script for every call, so its input grows with the length of the script. The live step sends only candidates and uses far less.
- Real-time recognition is billed per channel. Two channels are two streams.

**Proxy software on the PC**

A running proxy or accelerator leaves a system proxy setting behind. Going through it slows connections and cuts long-lived ones midway. By default the program does not use the system proxy.

## 10. Not verified

- Scoring, emotion, alerts, tickets, reports, script updates: tested against simulated interfaces only.
- Several agents on calls at once.
- Script suggestions were measured on one exam set only, not systematically on real calls.
- The recap, and the prompt change about copying table rows: not measured after being added.
- The emotion lexicon has no real samples behind it.
- Speakers are told apart by channel only. With mono audio the speaker cannot be determined, and three scoring items do not apply.
