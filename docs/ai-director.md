# AI Service Director

This is the reasoning layer added above the existing scripted cue engine (see
[docs/current-architecture.md](current-architecture.md) and
[docs/director.md](director.md)). It observes the live service, maintains an
authoritative `ServiceState`, asks **local Ollama** for a structured
decision, and executes typed actions through the policy engine.

```
MGX16 USB MAIN PCM (ch 1=pastor, 2=liturgist, 4=vocalist, 8=congregation)
    -> Silero VAD (per-channel speaking/silence) + per-role Whisper ASR
    -> AudioObserver -> ServiceContext (authoritative rolling state)
       (meter feed = energy VAD, no ASR: degraded fallback per channel)
                              |
                              v
                     AIServiceDirector (Ollama) -> DirectorDecision
                              |
                              v
                       AI Director mode gate
                (manual | assisted | ai_directed)
                              |
                              v
                        ActionEngine -> PolicyEngine (per-action confidence)
                              |
                 +------------+------------+
                 v            v            v
               ATEM          PTZ      EasyWorship
```

**Critical principle, unchanged:** the LLM never touches hardware. It returns a
`DirectorDecision` ([backend/app/ai/decision.py](../backend/app/ai/decision.py));
every action in it is validated by [`PolicyEngine.check_ai_decision`](../backend/app/policy/engine.py)
before [`ActionEngine`](../backend/app/director/action_engine.py) calls a real
service.

## Ollama inference configuration

Ollama runs on the EasyWorship PC and is called over its REST API by the shared
`ChatOllama` factory. `OLLAMA_BASE_URL` overrides the server; when empty the
backend auto-discovers Ollama on the EasyWorship PC (DHCP-safe: configured
EasyWorship host, the remote driver's / mDNS-discovered PC, localhost, then a
port-11434 subnet sweep; see `OLLAMA_DISCOVERY_*`). `OLLAMA_MODEL`, `OLLAMA_FAST_MODEL` and
`OLLAMA_VISION_MODEL` all default to `qwen3.8:latest`: the exact locally installed
tag, **not** `qwen3:8b` or a claim of official registry availability. Local metadata
reports 27.3B, family `qwen35`, with completion, tools, thinking and vision
capabilities. Other machines must explicitly provision matching tags or configure
compatible alternatives; no model downloads are performed by setup/start scripts.

Defaults: `OLLAMA_NUM_CTX=16384`, `OLLAMA_KEEP_ALIVE=10m`,
`OLLAMA_REASONING=false`, `LLM_TIMEOUT_SECONDS=480`, `LLM_MAX_TOKENS=1024`,
`LLM_TEMPERATURE=0.0`. `get_director_llm()`, `get_fast_llm()` and
`get_vision_llm()` request JSON output. The assistant uses normal `ChatOllama`
tool calls rather than forced JSON. Inference uses a bounded invocation wrapper;
valid JSON alone does not authorize actions or bypass typed parsing and policy.

`GET /health/ollama` replaces `/health/anthropic` and performs a bounded
metadata/inference check; `GET /health` does not invoke a model. When API
keys are configured, a caller without one gets the verdict only (see
[who sees what](#what-healthollama-shows-without-a-key)). See
[backend setup](backend-setup.md#ollama-inference-check) for the manual probe.
This migration changes neither RAG embeddings nor voice enablement. Optional
semantic vision stays opt-in, and voice playback stays disabled by default.

## Inference reliability (WO-AI)

Work order WO-CD-2026-12-22, section 11. Nothing in this section was run
against the production Ollama server; the on-site steps are in
[the checklist](#on-site-checklist-inference) and are still to be done.

### What the logs showed, and why

| Symptom | Cause |
| --- | --- |
| First cycle 34 s, reported as an inference failure | The model was loaded inside the first cycle's 3 s deadline; memory retrieval and the local embedding model's first load ran before the deadline, unbounded |
| Later cycles about 3.2 s against a 3 s deadline | Measured only as "timeout"; no stage was timed, so it was not visible whether prompt evaluation or generation was slow |
| Prompt estimate 922–923 tokens over a budget of 908 | With a 4096-token context the system prompt alone is about 2,700 estimated tokens. The over-budget prompt was logged and **sent anyway**; Ollama then drops the start of the prompt, which is where the rules and the output format are |
| The same failure every cycle | A model tag that is not installed, or a server that is still loading, failed the same way each time |

`LLM_TIMEOUT_SECONDS` (480) is the assistant's HTTP timeout and plays no
part here. The director's limit is `AI_DIRECTOR_DEADLINE_SECONDS`.

### The model is checked and loaded before the first cycle

[`app/agents/director_model.py`](../backend/app/agents/director_model.py)
starts in the background before the decision loop:

1. `GET /api/tags` on the configured server: is the director's tag
   installed? (A name without a tag means `:latest`.)
2. `POST /api/show`: the model's own context length and capabilities.
3. One log line, `AI Director effective configuration`, with what will
   actually be used and where each value came from: server (host and port
   only), model tag and whether it is `AI_DIRECTOR_MODEL` or
   `OLLAMA_FAST_MODEL`, configured / model / effective context, output
   reserve, deadline, keep-alive.
4. One small request through the director's own client (same model, context
   size, output schema and keep-alive, so the server does not reload for the
   real cycles), limited by `AI_DIRECTOR_WARMUP_TIMEOUT_SECONDS` (120), not
   by the cycle deadline.

| State | Cycles | Next |
| --- | --- | --- |
| `checking`, `warming` | return "continue" without calling the model; not a failure | - |
| `warm` | run | - |
| `missing` | return "continue"; the model is never called | rechecked every 60 s |
| `unsuitable` (the tag is not a text-generation model) | return "continue" | rechecked every 60 s |
| `unreachable` | run, and the circuit breaker handles what follows | rechecked every 15 s |
| `failed` (warm-up over its limit) | run | warm-up retried after 60 s |

When Ollama is found at a new address the check and the load run again,
and cycles wait for them: the cycle that notices does not call a model that
may not be loaded there. A recheck asked for while a check is running is not
lost; it runs when that one ends. Each check also discards the token
estimate learned from the previous model.
The startup banner is not evidence of which model is in use: read
`inference.model` in `GET /director/ai/status`, or `GET /health/ollama`.

Ollama must stay reachable from the local machine or LAN only. Do not
publish port 11434: the API has no authentication.

### The prompt budget is real

```
budget for the live prompt = effective context
                           - system prompt (estimated tokens)
                           - reply reserve (max(512, AI_DIRECTOR_MAX_TOKENS + 128))
```

- *Effective context* is `OLLAMA_NUM_CTX`, capped by the model's own
  context length when the server reports one.
- The token estimate starts at 3.5 characters per token and is corrected by
  the prompt token count the model reports for prompts it was actually sent.
  It only ever becomes more careful than 3.5, never less. A denser reading
  is believed when two replies in a row give one (the less extreme of the
  two is used), so one odd reply cannot shrink the budget for the rest of
  the run; sparser readings bring it back towards 3.5 a tenth at a time. A
  count too small to be the whole prompt is ignored. The estimate starts
  over whenever the model is checked again.
- There is no minimum budget. If the system prompt and the reserve already
  fill the context, the budget is zero or negative and nothing is sent.
- When the live prompt is too long it gives things up in this order:
  retrieved memory (to two items), transcript (to four lines), learned house
  style, all memory, transcript (to the last line), and only then the tail of
  the operator's house rules. TIMING, WHO IS SPEAKING, PLAN CURSOR, ON AIR,
  VISION and RECENT ACTIONS are never trimmed. When house rules are cut,
  the note that says so is counted in the budget, so the result fits.
- No single item can crowd out the rest: a transcript line is cut at 400
  characters, an action entry at 200, a remembered moment at 300, and at
  most eight remembered moments are rendered.
- A prompt that still does not fit is **not sent**. The cycle returns
  "continue" with `prompt rejected: ...`, the rejection is counted, and it is
  logged once per run of rejections, not every cycle. It is not counted as
  an Ollama failure.

The output schema is passed to Ollama as a sampling constraint, not as
prompt text, so it takes no context; what it constrains is covered by the
reply reserve.

### One cycle

`AIServiceDirector.decide()` does these in order and times each one:

| Stage | Bound | If it does not finish |
| --- | --- | --- |
| `context_ms` snapshot of the service context | - | - |
| `retrieval_ms` memory for the prompt | `AI_DIRECTOR_RETRIEVAL_TIMEOUT_SECONDS` (1) | the cycle goes on without memory; the retrieval is left to finish and no new one starts until it has |
| `prompt_ms` build and fit the prompt | - | rejected if it cannot fit |
| `inference_ms` the model call | `AI_DIRECTOR_DEADLINE_SECONDS` (3) | the request is cancelled; "continue"; counted by the circuit breaker |
| `validation_ms` parse and validate the reply | - | "continue" with the reason |

With them, from the server's own counters: `load_ms` (model load, zero when
warm), `prompt_eval_ms`, `eval_ms` (generation), `prompt_tokens`,
`output_tokens`, `tokens_per_second`. The runtime adds `queue_ms` (how long
the event that asked for the cycle waited) and `action_age_ms` (context read
to actions routed). One `AI Director timing` log line per cycle that reached
the model carries all of them.

Rules that hold for every cycle:

- **Not searching is not finding nothing.** When memory was not searched
  (the database is not ready for similarity search, or the embedding model
  is not loaded yet) the prompt says `None (memory not searched: ...)`.
  `None found for this moment.` is only said after a search that ran.
- **One decision at a time.** A second call while one is in flight returns
  "continue" at once. Events that arrive meanwhile are answered by the next
  cycle, which reads the context as it then is.
- **A late reply is never used.** Past the deadline the request is cancelled.
- **A reply cut off at the output limit is invalid**, even if what arrived
  happens to parse.
- **An invalid reply moves nothing.** Malformed JSON, a schema violation or
  an unknown action type all become "continue" with zero confidence and no
  actions, in every mode.
- **The circuit breaker is unchanged**: after a failure the model is not
  called for 1 s, doubling to 30 s with jitter, with one
  `AI_DIRECTOR_DEGRADED` and one `AI_DIRECTOR_RESTORED` event per outage. A
  bad *answer* is not an outage and does not open it.

### When a decision is too old to act on

Everything a decision proposes still goes through the proposal queue, the
dedupe ledger, the policy thresholds, the pacing rules and (in `assisted`
mode) the operator. Three more rules sit in front of those:

- **Context drift** (unchanged): a decision computed more than
  `AI_DIRECTOR_MAX_CONTEXT_DRIFT` context versions ago is dropped.
- **Program changed during the decision**: if the program output changed
  while the model was deciding (the operator on the panel, the cue engine,
  anything), a decision that carries actions is dropped. `AI_DECISION_STALE`
  now has a `reason`: `context_drift` or `program_changed`.
- **Approval-only when slow**: in `ai_directed` mode the model's actions are
  queued for the operator instead of executed when this decision took
  longer than `AI_DIRECTOR_AUTONOMOUS_MAX_LATENCY_SECONDS` (5), or when the
  95th percentile of the model's last cycles (up to 120, timeouts included,
  at least 10) is over it. One `AI_DIRECTOR_ADVISORY_ONLY` event is
  published when that starts and one when it ends. Set the limit to 0 to
  switch the rule off. The service-end recognizer and the song follower are
  not affected: they read hard signals, not the model.

A proposal's time-to-live now counts from when its context was read, not
from when the model answered, so a slow decision's proposal expires sooner.

Proposals that are waiting follow the same idea:

- **A cut waiting out its minimum hold is dropped when the picture
  changes.** In `ai_directed` mode an action the pacing rule holds back is
  retried when the hold ends. Any program change in the meantime (the
  operator, the cue engine, another action) now drops it, as do pausing the
  director and leaving `ai_directed` mode: it was right for a picture that
  is no longer on air. Without a change it still runs when the hold ends.
- **A decision made in time replaces the one left waiting by a slow one.**
  A proposal held for approval because its decision was slow no longer
  blocks the same action from a later, fast decision as a duplicate; the
  waiting one is dropped (`replaced by a decision made in time`).
- **One proposal is executed once.** A proposal being executed is claimed;
  an overlapping cycle skips it, and an approval arriving at that moment is
  answered `already being executed` and leaves the proposal alone.

### What `/health/ollama` shows without a key

`/health/` paths need no key. `GET /health/ollama` runs the model, and its
full answer includes the Ollama address, the discovery state and the model
tag. So:

| Caller | Answer | How often the model runs |
| --- | --- | --- |
| auth disabled, unauthenticated reads allowed, or no keys on a loopback host | full, as before | every request |
| a valid key (`X-API-Key` or `Authorization: Bearer`) | full, as before | every request |
| keys configured, no key or a wrong one | `ok`, `provider`, `capabilities`, `reply`, `error` only | at most once in 30 s; the answer in between is the last one |

The `error` text names the kind of failure, never the address.

### Choosing the deadline

Do not raise `AI_DIRECTOR_DEADLINE_SECONDS` because cycles time out. Measure
first, in rehearsal:

```powershell
cd backend
python scripts/benchmark_director.py                  # 30 trials at the current settings
python scripts/benchmark_director.py --deadline 12    # a provisional 10-15 s advisory deadline
python scripts/benchmark_director.py --out report.json
```

[`benchmark_director.py`](../backend/scripts/benchmark_director.py) warms
the model, then runs `decide()` 30 times on a fixed context and reports
p50/p95 for the whole cycle and each stage, tokens per second, the model's
memory as the server reports it (`/api/ps`) and, if `psutil` is installed,
this machine's CPU and RAM. It is decide-only: it creates no runtime,
action engine, policy engine or hardware client, so nothing the model
answers can be acted on. It does keep the model busy, so do not run it
during a service. The report leaves the server address out unless
`--show-server` is given.

Reading the result:

- p95 comfortably under the deadline: keep the deadline.
- `prompt_eval_ms` dominates: the prompt is the cost. A smaller context
  does not make it faster; fewer prompt tokens do (shorter house rules), and
  so does a model the machine can run faster.
- `eval_ms` dominates: generation is the cost. Lower `AI_DIRECTOR_MAX_TOKENS`
  or use a smaller model via `AI_DIRECTOR_MODEL`. Keep the larger model for
  the assistant.
- p95 over about 5 s whatever is tried: the model cannot meet a cue
  deadline on this machine. A longer deadline (10-15 s) is then acceptable
  **for advice only**: leave `AI_DIRECTOR_AUTONOMOUS_MAX_LATENCY_SECONDS` at
  5 and the director will queue what it proposes for approval. Cue-engine
  and operator control are unaffected.

### Reading it while it runs

`GET /director/ai/status` has two new blocks:

- `inference`: `last_error`, `last_timings`, `latency` (`samples`, `p50_ms`,
  `p95_ms`), `prompt` (`tokens`, `budget`, `trimmed`, `fits`, `rejected`,
  `calibration`), `retrieval` (`timed_out`, `skipped_busy`), `in_flight`,
  `skipped_in_flight`, `backoff`, and `model` (state, effective
  configuration, capabilities, warm-up and load seconds).
- `autonomy`: `advisory_only`, `reason`, `max_latency_seconds`.

`last_cycle` gained `stale_reason`, `queue_ms`, `advisory` and
`action_age_ms`. `GET /health/ready`'s `ai_director` row is `degraded` with
a fixed sentence while the model is loading, missing or unreachable, while
the breaker is open, or while the director is approval-only. No model tag,
address or error text appears there.

### Settings

| Setting | Default | Purpose |
| --- | --- | --- |
| `AI_DIRECTOR_WARMUP_ON_STARTUP` | true | check and load the director's model before the first cycle |
| `AI_DIRECTOR_WARMUP_TIMEOUT_SECONDS` | 120 | limit on that load |
| `AI_DIRECTOR_RETRIEVAL_TIMEOUT_SECONDS` | 1.0 | limit on memory retrieval inside a cycle |
| `AI_DIRECTOR_AUTONOMOUS_MAX_LATENCY_SECONDS` | 5.0 | above this (one decision, or the model's p95) actions wait for approval; 0 = off |
| `AI_DIRECTOR_DEADLINE_SECONDS` | 3.0 | unchanged |
| `AI_DIRECTOR_MAX_TOKENS` | 320 | unchanged; also sets the reply reserve |
| `OLLAMA_NUM_CTX` | 16384 | unchanged; now capped by the model's own context for the budget |

### Tests (fake Ollama)

[`tests/test_director_inference.py`](../backend/tests/test_director_inference.py)
runs the director's real client stack against
[`tests/_fake_ollama.py`](../backend/tests/_fake_ollama.py), an in-process
server that can be slow, cold, gone, wrong, or cut off. No socket is opened.

| Id | What is shown |
| --- | --- |
| L01 | budget arithmetic with no floor; memory and transcript given up before house rules; cut house rules still fit, note included; one huge item cannot crowd out the prompt; an unfittable prompt is never sent; the model's context caps the budget; the estimate follows two agreeing token counts, ignores one odd one, never goes above the starting ratio and starts over with a new model |
| L02 | a reply past the deadline is cancelled; a server that hangs up or refuses yields "continue" without its address; four concurrent calls make one request; slow retrieval is left behind and never piles up; unavailable memory costs the cycle nothing and is described as not searched |
| L03 | cycles wait for the warm-up, which uses the same request options; a warm-up over its limit is retried later; a missing tag is reported and never called; a new address is checked again before the next cycle, and a recheck asked for mid-check is kept; unreachable is a state without the address; the effective configuration names its sources |
| L04 | malformed, truncated, out-of-range and unknown-action replies move nothing in `ai_directed`; a reply cut off at the output limit is rejected; a decision is dropped when the program changed while it was made; a held cut is dropped when the operator cuts, pauses or changes mode (through the event bus as well), and still runs when nothing changed; one proposal is never executed twice; a proposal is as old as its context |
| L05 | failures open the breaker (no request while open), waits double to the cap, one success closes it, one event each way |
| L06 | the policy floor still applies; `assisted` queues and `manual` only watches; a slow decision waits for approval and can still be approved; a decision made in time replaces it; a slow model is approval-only until enough fast cycles have replaced the slow ones; the limit can be switched off; only the model's actions are held back |

### Migration notes (inference)

- No configuration change is required to start. Defaults keep the 3 s
  deadline and add the warm-up.
- **Check `OLLAMA_NUM_CTX` on the production PC.** The logged budget of 908
  corresponds to a 4096-token context. At that size the live prompt is
  trimmed hard on every cycle (memory and most of the transcript go first),
  and it is rejected outright if the model's tokenizer turns out denser than
  estimated. `inference.prompt` in the status shows `budget`, `trimmed` and
  `rejected`. A context of 8192 leaves room; what it costs in memory and
  time on that machine is what the benchmark is for.
- `AI_DECISION_STALE` payloads have a new `reason` field;
  `AI_ACTIONS_PENDING_APPROVAL` entries have `advisory` when held back for
  latency. Existing fields are unchanged.
- When a decision and the service-end recognizer both propose actions in
  the same cycle they are now announced as two `AI_ACTIONS_PENDING_APPROVAL`
  events instead of one.
- **`GET /health/ollama` without a key says less** once API keys are
  configured: no `base_url`, `discovery` or `model`, and at most one model
  call in 30 s. A monitor or script that reads those fields needs to send
  a key. With no keys on a loopback host, or with a key, nothing changes.
- A held proposal can now leave the queue with `AI_ACTIONS_PENDING_DROPPED`
  reasons `the program output changed while this was waiting` and
  `replaced by a decision made in time`.
- The startup order has one more step: the model check starts before the
  director runtime.

### Risk and rollback (inference)

- In `ai_directed` mode a model slower than the limit stops acting on its
  own and asks for approval. That is the intent; if it is not wanted on a
  given day set `AI_DIRECTOR_AUTONOMOUS_MAX_LATENCY_SECONDS=0`.
- A prompt that used to be sent over budget is now rejected, so a
  deployment that was limping along on truncated prompts will see
  "continue" decisions and `prompt rejected` until the context is enlarged
  or the house rules shortened. The status says so.
- `AI_DIRECTOR_WARMUP_ON_STARTUP=false` restores the old start (no check,
  no load; the first cycle pays for it).
- Rolling back is deploying the previous version; no stored data or schema
  is involved.

### On-site checklist (inference)

To be done in rehearsal with the AV operator. Not done as part of this change.

1. On the Ollama machine: `ollama list`. Record the exact tag and compare
   it with `inference.model.model` in `GET /director/ai/status`.
2. `GET /health/ollama` answers `ok`; the `ai_director` row of
   `GET /health/ready` goes from "model warming up" to `ok`.
3. Find `AI Director effective configuration` in the log; record the
   context, reserve, deadline and their sources.
4. Run `python scripts/benchmark_director.py --out report.json` (30 trials).
   Record p50, p95, tokens per second, model memory, CPU and RAM.
5. Repeat with `--deadline 12` and compare. Decide the deadline from the
   p95, as above.
6. In `assisted` mode, run a rehearsal service. Check `inference.prompt`
   (`rejected` stays 0), `inference.retrieval` and `inference.latency`.
7. Stop Ollama for a minute: the panel shows the director degraded, cue and
   manual control keep working, and it recovers by itself when Ollama is back.
8. Cut on the ATEM panel while a decision is in flight: no AI action
   follows it (`stale_reason: program_changed`).
9. Only after 4-8, and only if the p95 allows it, try `ai_directed` in
   rehearsal.

### Known limits (inference)

- The token estimate is characters divided by a calibrated ratio, not the
  model's tokenizer. It errs on the high side; a model whose tokenizer is
  denser than 3.5 characters per token is corrected for from its second
  reply, so its first two prompts use the starting ratio.
- A cut that was waiting out its hold is dropped on any program change,
  including one the operator made to a source the cut would also have
  suited. The next decision proposes it again if it still applies.
- The latency window forgets nothing until 120 newer cycles have replaced
  the slow ones (about eight minutes at the default poll interval), so
  approval-only ends that long after the model becomes fast again.
- A program change that arrives in the same instant the model answers can
  be seen too late to make that decision stale; the pacing rule (minimum
  hold after any program change) still applies to it.
- Cancelling a request stops this side waiting. Whether the server stops
  generating at once depends on Ollama.
- CPU and RAM in the benchmark are this machine's. If Ollama runs on
  another machine, only the model memory it reports itself is covered.

## Audio channel mapping (Yamaha MGX16)

Configurable, not hard-coded (`app/config.py`):

| Config key | Default | Role |
| --- | --- | --- |
| `MIXER_PASTOR_CHANNEL` | 1 | Pastor |
| `MIXER_LITURGIST_CHANNEL` | 2 | Liturgist |
| `MIXER_VOCALIST_CHANNEL` | 4 | Vocalist |
| `MIXER_CONGREGATION_CHANNEL` | 8 | Congregation mic |

[`AudioObserver`](../backend/app/audio/audio_observer.py) is a source arbiter.
When `MGX_USB_ENABLED=true` it captures per-channel PCM from the MGX16 **USB
MAIN** interface ([`usb_capture.py`](../backend/app/audio/usb_capture.py)), runs
real [Silero VAD](../backend/app/audio/silero_vad.py) and per-role Whisper, and
publishes role-attributed `AudioObservation`s into the shared
[`ServiceContext`](../backend/app/domain/service_context.py). If USB frames stall
(`MGX_USB_STALL_SECONDS`) it falls back **per channel** to the listen-only
meter feed (energy [`ChannelVAD`](../backend/app/audio/vad.py), no ASR) and emits
`PERCEPTION_DEGRADED`; on recovery it emits `PERCEPTION_RESTORED`.

**Signal conditioning.** Each role channel is decimated 48 k→16 k by a stateful
polyphase FIR (anti-aliased, continuous across capture blocks, pure numpy) and
stamped with the PortAudio ADC time mapped into the monotonic clock, so
`t_start`/`t_end` on `TRANSCRIPT` events line up with mixer and vision
timestamps. Dropped capture blocks are counted in
`usb_capture.status()["dropped_blocks"]`.

**Per-channel Silero.** Silero VAD is stateful, so every channel owns its own
model instance (weights from the pip `silero-vad` package, so it works offline;
`torch.hub` only as a fallback) and resets its state after
`VAD_SILERO_RESET_SILENCE_SECONDS` of silence. If Silero cannot load, the energy
VAD takes over with one `PERCEPTION_DEGRADED`.

**Whisper.** Utterances flush on a VAD pause (`SPEECH_SILENCE_HOLD_SECONDS`) or
every `WHISPER_MAX_UTTERANCE_SECONDS` (default 6) with
`WHISPER_UTTERANCE_OVERLAP_SECONDS` carried over, so transcript-driven cues lag
seconds, not 15–20 s. Decoding uses `vad_filter`, `WHISPER_BEAM_SIZE` (1 =
fastest) and no cross-utterance conditioning; concurrency is capped by
`WHISPER_MAX_CONCURRENCY`. Confidence = `exp(avg_logprob) × (1 − no_speech_prob)`
(duration-weighted over segments); lines under `WHISPER_MIN_CONFIDENCE` are
dropped and `is_singing` is published on every line.
`WHISPER_SKIP_SINGING_ROLES` (default empty, so the song follower still gets
lyrics) skips Whisper for sung utterances on the listed roles.

**Bleed suppression.** The congregation mic hears the pastor through the PA. A
channel whose RMS is more than `AUDIO_BLEED_SUPPRESS_DB` (12) below the loudest
co-active channel in the same ~200 ms window is treated as silence for VAD/ASR
(`AUDIO_BLEED_SUPPRESS_ENABLED`). `perception_status()` reports per-role
`rms_db`, `bleed_suppressed` and a `speaking_roles` map (`speaking`, `since`,
`last_spoke_at`) that the AI director's context mirrors.

**Transcription (corrected):** the MGX16 USB MAIN interface *does* deliver raw
per-channel PCM, so Whisper transcribes the role channels directly
([`WHISPER_ROLES`](../backend/app/audio/whisper_service.py), default
`pastor,liturgist,vocalist`; congregation is VAD-only). The earlier claim that
"the Yamaha meter feed has no raw PCM so Whisper cannot transcribe those
channels" applied only to the meter feed, which remains the degraded fallback.
The legacy local mic/line-in path
([`app/identity/audio_capture.py`](../backend/app/identity/audio_capture.py)) is
still supported.

**Mixer control:** still unavailable — the MGX16 has no published remote-control
protocol. Fader/mute automation is out of scope pending Yamaha's announced
Stream Deck / remote operation support (tracked as WO-MGX-CTRL-1).

## Vision observation & PTZ verification (WO-VISION-1)

Vision is an **observation and verification** source only — never an actor.
Gated by `VISION_ENABLED` (off = byte-identical to pre-WO).

- [`FrameCaptureService`](../backend/app/vision/frame_capture.py) — multi-input
  capture (`program` via USB/HDMI, per-camera `camera_<id>` via the PTZOptics
  `snapshot.jpg` endpoint at `VISION_SNAPSHOT_HZ`, or a `dir` replay source).
  Bounded diagnostic ring only; nothing persisted. Per-input stall emits
  `PERCEPTION_DEGRADED(vision:<input>)`.
- [`perception.py`](../backend/app/vision/perception.py) — anonymous person
  detection (`VISION_DETECTOR=auto|yolo|opencv_hog`, health-only fallthrough),
  per-role ROI (`VISION_ROLE_ROI_<ROLE>`), normalized subject offset, and
  black/frozen frame health. Publishes `VisionObservation`s into `ServiceContext`
  (`snapshot()["vision"]`).
- [`verification.py`](../backend/app/vision/verification.py) — after a PTZ preset
  recall, waits `PTZ_VERIFY_DELAY_MS`, grabs a frame, and classifies
  `verified` / `bad_framing` / `subject_absent` (empty-stage wait up to
  `PTZ_SUBJECT_WAIT_SECONDS`) / `unverified`. On `bad_framing`/black while on
  **preview**, a pending ATEM cut/auto is blocked for `PTZ_BLOCK_SECONDS`
  (operator override via `override`). The consecutive-`unverified` ladder
  (`PTZ_UNVERIFIED_MAX`) drops `camera_change` to assisted. `PTZ_VERIFY_ACTION=log`
  is observation-only.
- [`semantic.py`](../backend/app/vision/semantic.py) — optional Ollama vision tier
  (`VISION_LLM_ENABLED`, rate-limited), fires only on defined triggers and parses
  a whitelist of typed context fields — **never actions**.
- [`evidence.py`](../backend/app/vision/evidence.py) — registers `person_in_roi`
  corroboration and a `black`-frame veto with WO-CONF-1's evidence engine when
  present; otherwise verdicts go to `ServiceContext` only (one-line wire-up later).
- A camera whose frame is stale, black or missing is reported to the model as
  **unknown** (`person_present` and `person_in_roi` are `null`, `stale` is
  set), never as an empty stage, and the prompt adds `No usable frame for:
  <cameras>. That is not evidence the stage is empty; do not act on it.`

## Service state & plan

[`ServiceState`](../backend/app/domain/service_state.py) is the formal state
machine (`PRE_SERVICE` → ... → `POST_SERVICE`). [`ServicePlan`](../backend/app/domain/service_plan.py)
is the **advisory** Sunday-service outline the AI is given as context — not a
rigid script. The AI is expected to *deviate* from it (e.g. an unplanned
announcement) rather than blindly following it.

### Context sync (what the AI actually sees)

The `ServiceContext` is kept current by
[`ContextSync`](../backend/app/director/context_sync.py), not by the AI's own
actions. ATEM `PROGRAM_CHANGED`/`PREVIEW_CHANGED` set program, preview,
`last_cut_at` and the framing role on air (`slides`, or the PTZ role whose
preset matches the camera's current preset); EasyWorship read-back sets the
live item label and slide; VAD `AUDIO_STARTED`/`AUDIO_STOPPED` maintain a
per-role `speaking_roles` map; the cue engine's `DIRECTOR_CUE_ENTERED` sets the
plan cursor. Every mutation bumps `version`. `snapshot()` therefore includes
`active_speakers`, `speaking_roles` (with `is_singing`), `atem_preview`,
`seconds_in_state`, `seconds_since_last_cut`, `plan_cursor` (previous / current
/ next plan element with expected camera role and slide item) and
`transcript_recent` (last 8 lines with age, confidence, singing flag). Transcript
lines carry `confidence`, `t_start`, `t_end` and `is_singing` from Whisper.

### Phase reconciliation (the LLM proposes, hard signals decide)

The LLM only *proposes* `service_state`;
[`PhaseReconciler`](../backend/app/director/phase.py) decides. While the cue
engine runs, the current cue's state is authoritative and proposals cannot
override it. Otherwise a proposal is accepted only if
`confidence >= AI_DIRECTOR_MIN_CONFIDENCE` **and** a hard signal agrees
(`PHASE_LLM_REQUIRES_HARD_SIGNAL`): the live EasyWorship item maps to that
state, it is the current or next plan element, or the speaking pattern implies
it (`PHASE_SINGING_SECONDS` of vocalist/congregation = song family; the pastor
speaking that long with nobody singing = sermon family when the plan expects
one). Cue entry and EasyWorship item changes move the state on their own
(source `cue` / `easyworship`); audio alone never does. Every proposal is
published as `AI_PHASE_PROPOSAL` with the verdict and reason, and
`phase_reconciler.status()` exposes the last decision, the signals it saw and a
short history.

New states: `special_music`, `childrens_message`, `prayers`, `offertory`,
`video`. The cue → plan mapping is a data table
(`CUE_PLAN_DEFAULTS` in [`plan_builder.py`](../backend/app/director/plan_builder.py));
any cue can override `state`, `speaker_role`, `camera_role`,
`easyworship_item` and `followable` through fields on the `Cue` model, which is
how a per-church profile adapts the liturgy without code. The follower's
followable states are the canonical `FOLLOWABLE_STATES` set (songs, hymns,
call to worship, scripture, prayers such as the Lord's Prayer).

[`ServiceContext`](../backend/app/domain/service_context.py) is the
**application-owned** short-term memory: current state, last ~30 transcript
lines, current camera role/ATEM program/EasyWorship item, and the last AI
decision. The AI Director does not rely on the model's own conversational memory
— this context is rebuilt and supplied fresh every decision cycle.

## AI Director decisions

[`AIServiceDirector.decide()`](../backend/app/ai/service_director.py) sends a
`ServiceContext` snapshot to Ollama
([system prompt](../backend/app/ai/prompts/service_director.txt)) and parses a
strict-JSON `DirectorDecision`:

```json
{
  "decision": "transition",
  "confidence": 0.91,
  "reason": "Call to Worship appears complete",
  "service_state": "opening_prayer",
  "actions": [
    { "type": "EASYWORSHIP_NEXT" },
    { "type": "ATEM_AUTO" },
    { "type": "PTZ_SELECT_ROLE", "camera_role": "liturgist" }
  ]
}
```

Each action carries its own `confidence` and `reason` (filled from the decision
level when the model omits them); `decision` is validated against
`continue | transition | deviate`, confidence against 0–1 and action types
against `DirectorActionType`. Every decision also records `cycle_id`,
`context_version` (the `ServiceContext.version` it was computed from) and
`latency_ms`.

If Ollama is unavailable, times out, or the response can't be parsed, it falls back to
`{"decision": "continue", "confidence": 0.0}` — never a fabricated action.

**Prompt structure.** Each cycle renders the `ServiceContext` snapshot into
delimited sections — TIMING, WHO IS SPEAKING, PLAN CURSOR, ON AIR, VISION,
RECENT TRANSCRIPT (lines under `AI_DIRECTOR_TRANSCRIPT_MIN_CONFIDENCE` hidden),
RECENT ACTIONS + PREVIOUS DECISION, HOUSE RULES, MEMORY — while the system
prompt ([`prompts/service_director.txt`](../backend/app/ai/prompts/service_director.txt))
carries the shot grammar, pacing rules, speaker-change handling and five worked
examples. HOUSE RULES is the operator's `AI_DIRECTOR_HOUSE_RULES_FILE`
(`data/house-rules.md`, seeded from
[`prompts/house_rules_default.md`](../backend/app/ai/prompts/house_rules_default.md))
plus 3–6 learned bullets from the operator's own slide advances and shots in the
same service state. The prompt is kept inside `OLLAMA_NUM_CTX` by trimming
memory, then transcript, then house rules; the token estimate is written to the
cycle log.

**Deadline and model.** The director runs on `AI_DIRECTOR_MODEL` (empty =
`OLLAMA_FAST_MODEL`) with Ollama structured output (a JSON-schema `format`) and
a hard `AI_DIRECTOR_DEADLINE_SECONDS` (3 s) around the call; `LLM_TIMEOUT_SECONDS`
still governs the assistant. A slow answer becomes `continue` with a reason such
as `inference failed: deadline of 3s exceeded`, never a late cut.

**Degraded inference.** Consecutive Ollama failures back off exponentially (1 s
doubling to 30 s, jittered); cycles during the wait are skipped. The bus gets one
`AI_DIRECTOR_DEGRADED {reason, consecutive_failures, next_retry_seconds}` per
outage and `AI_DIRECTOR_RESTORED` on recovery. Invalid model output is not an
outage and does not back off. `/health/ollama` is unchanged.

## Pacing, proposal queue and phase gating

**Pacing rules.** On-air AI actions (`PTZ_*`, `ATEM_CUT/AUTO/SET_PROGRAM`) are
paced inside [`ActionEngine`](../backend/app/director/action_engine.py): no cut
within `MIN_CAMERA_HOLD_SECONDS` of the last program change
(`service_context.last_cut_at`, including operator cuts seen via
`PROGRAM_CHANGED`), `CAMERA_SWITCH_COOLDOWN_SECONDS` between actions of one
category, and at most `MAX_CONSECUTIVE_SWITCHES` AI switches in a row (an
operator cut resets the streak). These rules used to apply only to the vision
path; the AI path now cannot cut every poll.

**Speech boundary.** A camera/ATEM cut is *held* while the on-air speaker role
has been speaking continuously for more than `AI_CUT_SPEECH_BOUNDARY_SECONDS`
(0.8 s; 0 disables) unless the action carries `urgent: true`. A hold is not a
rejection: the proposal stays queued with `held_reason` (`AI_ACTION_HELD`) and
is retried every tick until it runs or its TTL expires. `ATEM_SET_PREVIEW` and
operator approvals are never paced.

**Proposal queue.** Every AI-runtime proposal (LLM director, song follower,
service-end, `/director/observe` cue advances) enters one
[`ProposalQueue`](../backend/app/director/proposals.py): each gets a uuid `id`,
expires after `AI_DIRECTOR_PENDING_TTL_SECONDS` (90 s), a newer proposal in the
same category supersedes an older pending one unless the pending one came from
a higher-priority source (operator > cue_engine > song_follower > ai_director >
vision), and the same effect within `AI_DIRECTOR_DEDUPE_SECONDS` (5 s) is
dropped (`AI_PROPOSAL_DROPPED`). A recent-effects ledger also drops
`EASYWORSHIP_NEXT/PREVIOUS/SELECT` when EasyWorship was commanded in that window
and `ATEM_CUT/AUTO/SET_PROGRAM` when the program bus changed in that window, so
a cue-engine cut 2 s ago blocks a duplicate AI cut. Approve and reject by id:
`POST /director/ai/pending/{id}/approve|reject` (a numeric index is still
accepted for one release); `GET /director/ai/pending` lists the queue with
`held_reason`, `age_seconds` and `expires_in_seconds`, which the operator panel
shows as a countdown.

**Stale decisions.** Decisions whose `context_version` trails the live context
by more than `AI_DIRECTOR_MAX_CONTEXT_DRIFT` mutations are discarded
(`AI_DECISION_STALE`); every cycle logs `latency_ms` and a `cycle_id`, including
failed ones (`kind: cycle` records in the cycle log).

**Adaptive confidence.** Only explicit operator feedback (approve/reject) moves
thresholds, per `(category, service_state)`; auto-executions are not feedback.
The policy base is a hard floor, tightening is capped at
`AI_DIRECTOR_ADAPTIVE_MAX`, and deltas persist in `AI_DIRECTOR_ADAPTIVE_FILE`
(`data/adaptive-confidence.json`), visible under `adaptive_confidence` in
`GET /director/ai/status`. Vision observations older than
`AI_DIRECTOR_EVIDENCE_MAX_AGE_SECONDS` (3 s) never veto; predictive preview
never moves a camera that is currently on program (`PTZ_PRESTAGE_SKIPPED`) and
never runs in manual mode.

**One decision path.** The older keyword `DirectorAI` (`POST /director/observe`)
no longer advances anything itself: it submits a `CUE_ADVANCE` proposal to the
same queue and honours the operating mode. The unused LangGraph scaffolding
(`agents/graph.py`, `agents/state.py`, `agents/prompts.py`) was removed.

## Retrieval-augmented context (production memory)

**Structured memory.** Observations carry JSONB `metadata` (`service_state`,
`speaker_role`, `camera_role`, `atem_input`, `easyworship_item`, `outcome`, ...).
The director uses `retrieve_similar_moments(state, speaker_role, category, limit)`
— filter by state and category first, then rank by pgvector similarity — and
skips retrieval entirely when only the hashed embedding tier is available
(near-random hits are worse than none). `summarize_house_style()` turns the
operator's recorded advances and shots for the current state into the learned
bullets appended to HOUSE RULES. The additive migration
`20261030_memory_structured_metadata_v1` adds the column and runs at startup.

Each decision cycle, [`AIServiceDirector._retrieve_history()`](../backend/app/ai/service_director.py)
searches production memory ([`app/memory/production_memory.py`](../backend/app/memory/production_memory.py),
the same store [`search_past_services`](../backend/app/agents/assistant_tools.py) uses for the
chat assistant) for past observations similar to the current state + recent
transcript, and includes any results above `AI_DIRECTOR_MEMORY_MIN_SIMILARITY`
(default `0.15`) in the prompt as **advisory-only history** — the
[system prompt](../backend/app/ai/prompts/service_director.txt) explicitly
tells the model to prefer live signals over it when they conflict. This is
retrieval, not training: nothing is fine-tuned, and a retrieval failure (e.g.
no database) just means the model reasons without history, same as before this
existed. Retrieval has its own time limit inside a cycle
(`AI_DIRECTOR_RETRIEVAL_TIMEOUT_SECONDS`), is skipped at no cost while the
database is not ready (see [memory database](memory-database.md)), and never
starts loading the local embedding model. Config: `AI_DIRECTOR_USE_MEMORY_RAG` (default `true`),
`AI_DIRECTOR_MEMORY_RESULTS` (default `5`), `AI_DIRECTOR_MEMORY_MIN_SIMILARITY`
(default `0.15`). Besides cue and AI history, memory holds the operator's own
slide advances (`operator_slide_advance`, see
[Learning from the operator](#learning-from-the-operators-own-slide-advances)).

Retrieval quality depends on [`app/memory/embeddings.py`](../backend/app/memory/embeddings.py),
which tries three tiers in order (`EMBEDDING_PROVIDER=auto`, the default):
1. Voyage AI's `voyage-4-large` (`VOYAGE_API_KEY` set) — independent paid embedding
  API, not replaced by this Ollama inference migration.
2. Locally-run `nomic-embed-text-v1.5` (Hugging Face, via `sentence-transformers`) —
  free, no API key; model weights may need downloading on first use.
3. A deterministic local hashed bag-of-words embedding — last resort, no ML dependency.

Each tier falls through to the next on missing config or a runtime error, so
retrieval keeps working even with no external dependencies configured at all.
Force a specific tier with `EMBEDDING_PROVIDER=voyage|nomic|hashed`. The
retrieval call itself runs off the event loop (`asyncio.to_thread`) so a
slow/blocked network or model-load call never stalls the live decision loop.

### Indexed RAG storage

Production-memory retrieval now executes cosine-distance queries inside
PostgreSQL, using pgvector HNSW expression indexes over the existing float
arrays. The query retains the distance operator directly in `ORDER BY` with a
server-side limit, rather than loading all records into Python.

Each observation stores its actual `embedding_space` (provider, model/revision,
dimension). This includes fallback results: a hashed fallback is never labelled
as Voyage. Queries filter by space **and** dimension; even equal-length vectors
from different models cannot mix. Unlabelled legacy rows are excluded until
explicitly re-embedded. A model change does not make existing vectors compatible.
HNSW is approximate, not a guarantee of exact top-K recall.

Run the [additive migration and optional backfill](backend-setup.md#database-migrations)
before deploying this version; [memory-database.md](memory-database.md) covers
installing pgvector, the backup and restore check, and what happens while
the server lacks it. Inspect `GET /api/memory/status` for pgvector,
index readiness and space counts. Indexed dimensions are 256/768/1024/1536;
other supported sizes use exact server-side search. pgvector improves query
execution, not embedding quality; the local deployment still uses hashed vectors.

## Action engine & policy thresholds

[`ActionEngine`](../backend/app/director/action_engine.py) maps each
`DirectorActionType` to a confidence category and checks it against
`PolicyEngine.check_ai_decision`:

| Category | Action types | Config threshold |
| --- | --- | --- |
| `camera_change` | `PTZ_SELECT_ROLE`, `PTZ_PRESET` | `CONFIDENCE_CAMERA_CHANGE` (0.85) |
| `slide_change` | `EASYWORSHIP_NEXT/PREVIOUS/SELECT` | `CONFIDENCE_SLIDE_CHANGE` (0.85) |
| `atem_transition` | `ATEM_CUT/AUTO/SET_PROGRAM/SET_PREVIEW` | `CONFIDENCE_ATEM_TRANSITION` (0.90) |
| — | `SERVICE_STATE_CHANGE` | not gated (no hardware) |

Rejected actions are logged and published as `AI_ACTION_REJECTED` on the event
bus; they never reach hardware.

An approved action whose equipment call fails (the switcher's session is
gone, the camera or EasyWorship does not take the command) is published as
`AI_ACTION_FAILED` with the reason `did not complete (<ErrorType>); the
equipment may or may not have acted: check it before repeating`, and returned
as approved but not executed, with `failed: true`. It is not counted for
pacing, the rest of the cycle goes on, and
`POST /director/ai/pending/{i}/approve` answers `executed: false` and
`failed: true` with that reason; the panel shows "Not carried out". The cycle
log records `failed` (or `failed_after_approval`), not `rejected`. It is not
retried. See
[operations-readiness.md](operations-readiness.md#failed-inputs-do-not-authorize-actions).

## Camera roles (PTZ)

The AI selects **roles**, never raw pan/tilt/zoom or camera ids
(`camera_service.move_to_role("pastor")`). Role → camera + preset is
configuration (`app/config.py`), e.g. `CAMERA_ROLE_PASTOR_CAMERA=1`,
`CAMERA_ROLE_PASTOR_PRESET=1`.

## EasyWorship state

With the EasyWorship 7.3+ remote-protocol driver (the default when reachable,
see [docs/director.md](director.md#easyworship-slide-control)), EasyWorship
pushes its live position (`pres_no`, `slide_no`) back to
[`EasyWorshipService`](../backend/app/easyworship/service.py). `select_item(label)`
is then an absolute `gotoSchedule N` + presentation start, confirmed against
the reported `pres_no`; `next_slide`/`next_item` likewise return failure (and
publish `EASYWORSHIP_UNCONFIRMED`) if EasyWorship never reflects the change.
Only with the keystroke fallbacks does the service revert to best-effort
index counting, which stays accurate only if all navigation goes through it.

An optional OCR check ([`app/easyworship/slide_verification.py`](../backend/app/easyworship/slide_verification.py),
`SLIDE_VERIFY_ENABLED`) independently confirms a commanded slide
change actually took visible effect, using a dedicated camera-2 capture -- see
[docs/director.md](director.md#slide-change-verification-via-ocr-wo-ewverify-1).
Change-detection alone cannot confirm the slide is semantically *correct*;
lyric-aware semantic verification (`SLIDE_VERIFY_SEMANTIC_ENABLED`) closes that
gap for congregational singing.

## Operating modes

Set via `AI_DIRECTOR_MODE` or `POST /director/ai/mode {"mode": "..."}`:

- **manual** — the AI Director only observes/logs; no actions are queued or
  executed (the human, or the existing cue engine, drives everything).
- **assisted** — proposed actions are queued (`GET /director/ai/status`) for
  the operator to approve/reject (`POST /director/ai/pending/{i}/approve|reject`).
- **ai_directed** — approved (policy-gated) actions execute automatically.

This is orthogonal to the existing cue engine's own autonomous/assisted/manual
distinction ([docs/director.md](director.md#operating-modes)) — the cue engine
remains available as the deterministic fallback script.

## Replay mode

[`backend/scripts/replay_service.py`](../backend/scripts/replay_service.py)
replays a recorded list of `AudioObservation`s through `AIServiceDirector`
with **no hardware execution** (no `ActionEngine`, no policy engine), so
decisions from a real recorded Sunday service can be reviewed before trusting
`ai_directed` mode live:

```powershell
python scripts/replay_service.py path/to/recording.json
```

To measure latency instead of reviewing decisions, use
[`benchmark_director.py`](#choosing-the-deadline) (also decide-only).

## API summary

| Method | Path | Description |
| --- | --- | --- |
| GET | `/director/ai/status` | Mode, `ServiceContext` snapshot, pending actions, `inference` (model state, stage timings, p50/p95, prompt budget) and `autonomy` (approval-only and why) |
| GET/POST | `/director/ai/mode` | View/set `manual`\|`assisted`\|`ai_directed` |
| POST | `/director/ai/tick` | Manually trigger one decision cycle (testing) |
| POST | `/director/ai/pending/{i}/approve` | Execute a pending assisted-mode action |
| POST | `/director/ai/pending/{i}/reject` | Discard a pending action |

The frontend [`AIDirectorPanel`](../frontend/src/components/AIDirectorPanel.tsx)
(via [`useAIDirector`](../frontend/src/hooks/useAIDirector.ts)) shows the mode
switch, current state/speaker/transcript, the latest decision, and pending
actions to approve/reject.

## Testing

All hardware is mocked; no live ATEM/PTZ/EasyWorship/mixer required:

- [`tests/test_audio_vad.py`](../backend/tests/test_audio_vad.py) — VAD speaking/silence transitions.
- [`tests/test_service_context.py`](../backend/tests/test_service_context.py) — rolling context memory.
- [`tests/test_ai_policy.py`](../backend/tests/test_ai_policy.py) — per-category confidence thresholds.
- [`tests/test_ai_service_director.py`](../backend/tests/test_ai_service_director.py) — LLM response parsing + safe fallback (mocked LLM); retrieved-history inclusion/filtering/failure handling.
- [`tests/test_director_inference.py`](../backend/tests/test_director_inference.py) — the director against a fake Ollama: prompt budget, deadlines and cancellation, cold start, stale and invalid replies, circuit breaker, approval gate (L01–L06).
- [`tests/test_embeddings.py`](../backend/tests/test_embeddings.py) — Voyage / nomic / hashed embedding tiering and fallthrough.
- [`tests/test_action_engine.py`](../backend/tests/test_action_engine.py) — policy-gated dispatch to mocked ATEM/PTZ/EasyWorship.
- [`tests/test_ai_director_runtime.py`](../backend/tests/test_ai_director_runtime.py) — manual/assisted/ai_directed mode gating.
- [`tests/test_text_follower.py`](../backend/tests/test_text_follower.py) — ASR→slide alignment, end-of-slide/catch-up triggers, OCR mode, cooldown (Phase 1).
- [`tests/test_slide_text_source.py`](../backend/tests/test_slide_text_source.py) — slide-text library, camera-2 OCR reader, in-item next slide (Phase 1).
- [`tests/test_operator_learning.py`](../backend/tests/test_operator_learning.py) — recording manual advances (EasyWorship + camera 2), learned cues and slide-time guard in the follower.
- [`tests/test_predictive_ptz.py`](../backend/tests/test_predictive_ptz.py) — preview staging without a program cut (Phase 2).
- [`tests/test_service_end.py`](../backend/tests/test_service_end.py) — arm/fire recognition and permission-gated shutdown bundle (Phase 3).
- [`tests/test_autonomy.py`](../backend/tests/test_autonomy.py) — learning recorder, adaptive confidence bounds, evidence-fusion veto (Phase 4).
- [`tests/test_ai_director_autonomy.py`](../backend/tests/test_ai_director_autonomy.py) — the above wired through the runtime's mode gate.

## Autonomy roadmap (Phases 1–4)

Four components move the director from *assisted* toward trustworthy full
autonomy. All except the Phase 1 song follower are gated off by default
(`settings` flags below). Proposals from
these components honor `AI_DIRECTOR_MODE` — in `assisted` (the default) they are
queued for operator approval, never executed silently.

### Phase 1 — song/reading text-follow slide advance (on by default)

[`text_follower.py`](../backend/app/director/text_follower.py) follows the
congregation (ch 8), liturgist (ch 2) and vocalist line by line and proposes
`EASYWORSHIP_NEXT_SLIDE` (next slide *within* the live item) once the reader
reaches the end of the live slide. The congregation reads from the screen, so
the trigger is "closing words of the current slide heard"; hearing the next
slide's opening words (text known by heart) is a catch-up trigger.

- `TextFollower` is a pure, hardware-free aligner (LCS match of the slide's
  closing words, a minimum read-through of the slide, and an opening-anchor gate
  for catch-up; repeated choruses don't catch up early). It also implements the
  `LyricMatcher` protocol for the WO-EWVERIFY-3 semantic slide check.
- `SongFollowerService` is driven by `TRANSCRIPT` events as they arrive (not by
  the slower AI decision tick), role-filtered and cooldown-limited. Proposals go
  through the same mode gate as AI decisions; in `assisted` only the newest
  slide advance stays pending, and an approval made after the live item changed
  is refused.
- Slide text ([`slide_text_source.py`](../backend/app/director/slide_text_source.py)):
  1. Per-item texts supplied by the operator — `PUT /api/director/slide-texts`
     `{"label": "Call to Worship", "text": "..."}` with a blank line between
     slides (labels match the EasyWorship items in
     [`plan_builder.py`](../backend/app/director/plan_builder.py)). Persisted to
     `SONG_FOLLOWER_TEXTS_FILE`. Gives the slide count, so it never runs past the
     last slide; the position re-syncs from EasyWorship's reported `slide_no`.
  2. Otherwise OCR of the camera-2 (EasyWorship PC) slides feed captured on
     `SLIDE_VERIFY_DEVICE`. Copyright/CCLI footers are dropped; after an advance
     it waits for the screen to change before following again. Each slide read
     is remembered per item + EasyWorship `slide_no` in
     `SONG_FOLLOWER_OCR_LEARN_FILE` (`SONG_FOLLOWER_OCR_LEARN`), so later passes
     through the item also know the next slide (catch-up look-ahead).
- Manual slide changes: every `SONG_FOLLOWER_WATCH_SECONDS` the runtime re-reads
  EasyWorship's live slide and the camera-2 OCR, even when nobody is singing. If
  the operator moved the slide, the follower resyncs (`SLIDE_FOLLOWER_RESYNCED`)
  and pending advances the live slide has moved past are dropped
  (`AI_ACTIONS_PENDING_DROPPED`); approving one later is refused.
- Confidence: the transcript match is scaled by the speaker's role weight
  (`SONG_FOLLOWER_ROLE_WEIGHTS`; the congregation room mic counts for less),
  then, with supplied texts, blended with how well camera 2 matches the slide
  the follower thinks is live (`SONG_FOLLOWER_SCREEN_WEIGHT`). Below
  `SONG_FOLLOWER_MIN_CONFIDENCE` nothing is proposed; the `slide_change` policy
  threshold still applies in `ai_directed`. Each proposal carries `role`,
  `audio_confidence` and `screen_agreement`.
- When: `SONG_FOLLOWER_SCOPE=cues` follows only the cues in `SONG_FOLLOWER_CUES`
  (or, without the cue engine, song / call to worship / prayer / scripture
  service states); `texts` (default) also follows any live item with supplied
  texts; `always` follows every live item, OCR included.
- `EasyWorshipService.next_slide_in_item()` steps back if `next_slide` rolled
  into the next schedule item (remote-protocol driver only), so the cue
  engine's own `next_item` never skips an item.
- ASR: the follower's roles are added to `WHISPER_ROLES` while it is enabled.
- `GET /api/director/follower` shows what it is tracking.
- Config: `SONG_FOLLOWER_ENABLED`, `SONG_FOLLOWER_MIN_CONFIDENCE`,
  `SONG_FOLLOWER_MIN_ANCHOR_WORDS`, `SONG_FOLLOWER_TAIL_WORDS`,
  `SONG_FOLLOWER_ROLES`, `SONG_FOLLOWER_COOLDOWN_SECONDS`, `SONG_FOLLOWER_CUES`,
  `SONG_FOLLOWER_TEXTS_FILE`, `SONG_FOLLOWER_OCR_ENABLED`,
  `SONG_FOLLOWER_OCR_WAIT_SECONDS`, `SONG_FOLLOWER_SCOPE`,
  `SONG_FOLLOWER_WATCH_SECONDS`, `SONG_FOLLOWER_OCR_LEARN`,
  `SONG_FOLLOWER_OCR_LEARN_FILE`, `SONG_FOLLOWER_SCREEN_WEIGHT`,
  `SONG_FOLLOWER_ROLE_WEIGHTS`.

#### Learning from the operator's own slide advances

[`operator_learning.py`](../backend/app/director/operator_learning.py) runs in
every mode (including `manual`) and watches EasyWorship's live slide (remote
read-back) and the camera-2 OCR. A slide change this app didn't command within
`OPERATOR_LEARNING_COMMAND_WINDOW_SECONDS` is the operator's click, and is
recorded with:

- the slide's text read off camera 2 (two agreeing OCR reads; a stale read of
  the old slide right after the change is ignored), else the supplied/learned
  text for that item + slide number;
- the last `OPERATOR_LEARNING_TAIL_WORDS` heard on the follower's channels in
  the `OPERATOR_LEARNING_CONTEXT_SECONDS` before the click, who said them, and
  how long after the last word the click came;
- how long the slide was up, the EasyWorship item (its service-plan label, from
  `pres_no` + `EASYWORSHIP_SCHEDULE_OFFSET`, else the live cue) and slide number.

Without EasyWorship read-back (keystroke/agent drivers) camera 2 alone detects
the change (two agreeing reads of new text). Forward advances within an item go
to `OPERATOR_LEARNING_FILE`, keyed by the slide's *text*, so the same song is
recognised in any later service whatever the plan calls it. Every advance,
item change and step back also goes to production memory as an
`operator_slide_advance` observation (`OPERATOR_LEARNING_MEMORY`), where the AI
director's retrieval finds it next to the cue history of uploaded service plans.
The slides it reads also feed `SONG_FOLLOWER_OCR_LEARN_FILE`, even when the
follower isn't active.

Once a slide has `OPERATOR_LEARNING_MIN_SAMPLES` samples the follower uses them:

- **Learned cues:** the words the operator advanced after become an extra
  trigger (`trigger: operator_cue`). They are in ASR's own words, so they work
  where Whisper consistently mishears the lyric.
- **Typical slide time:** no advance is proposed before
  `OPERATOR_LEARNING_MIN_DWELL_FRACTION` of the median time the operator kept
  that slide up.

Advances the app made (AI director, cue sheet, approved proposals) are not
learned as operator behaviour. `GET /api/director/operator-advances` shows the
recorder state and the learned history. Config: `OPERATOR_LEARNING_ENABLED`,
`OPERATOR_LEARNING_POLL_SECONDS`, `OPERATOR_LEARNING_COMMAND_WINDOW_SECONDS`,
`OPERATOR_LEARNING_CONTEXT_SECONDS`, `OPERATOR_LEARNING_TAIL_WORDS`,
`OPERATOR_LEARNING_FILE`, `OPERATOR_LEARNING_MAX_SAMPLES`,
`OPERATOR_LEARNING_MIN_SAMPLES`, `OPERATOR_LEARNING_MIN_DWELL_FRACTION`,
`OPERATOR_LEARNING_MEMORY`.

### Learning from the operator's camera work

[`operator_shots.py`](../backend/app/director/operator_shots.py) runs in every
mode and watches the ATEM bus. A `PROGRAM_CHANGED` this app did not command
(`commanded: false`, and no app preset recall or program change within
`OPERATOR_SHOTS_COMMAND_WINDOW_SECONDS`) is the operator's cut and is recorded
with the service state and plan element, who was speaking (and whether
singing), the shot taken (ATEM input, framing role via the camera's current
preset, preset id), how long the previous shot was up, cut vs auto transition,
the last `OPERATOR_SHOTS_TAIL_WORDS` heard, and how long after a speaker change
the cut came. A preset the operator recalls while the PTZ camera is on program
or preview is recorded as a `reframe` sample. Samples go to
`OPERATOR_SHOTS_FILE`, keyed by `(service_state, speaker_role)` (newest
`OPERATOR_SHOTS_MAX_SAMPLES` per key), and to production memory as
`operator_shot` observations with structured metadata.

Once a key has `OPERATOR_SHOTS_MIN_SAMPLES` samples: `preferred_shot()`
(majority with share ≥ `OPERATOR_SHOTS_MIN_SHARE`) overrides the configured
role shot in `resolve_role_shot` (source `operator`), `typical_hold()` raises
the AI's minimum hold for that part of the service toward what the operator
actually does (`OPERATOR_SHOTS_HOLD_FRACTION` of the median), and
`summarize_house_style` turns the memory rows into prompt bullets such as
*"During sermon you stay on the pastor shot (preset 3) 92% of the time and cut
to wide roughly every 4 min"*, *"Speaker change → cut within ~2.5 s"*,
*"Typical hold during announcement ~14 s"*. Cuts and preset recalls the app
made (cue engine, AI action engine, predictive preview, service end) are never
learned as operator behaviour. `GET /api/learning/operator-shots`,
`/api/learning/operator-advances` and `/api/learning/house-style?state=` expose
the learned state.

### Phase 2 — event-driven ticks + predictive PTZ preview

- The decision loop ([`ai_director_runtime.py`](../backend/app/director/ai_director_runtime.py))
  now wakes on meaningful perception events (VAD start/stop, EasyWorship state,
  perception degraded/restored) via an `asyncio.Event`, debounced by
  `AI_DIRECTOR_EVENT_MIN_INTERVAL_SECONDS`. With `AI_DIRECTOR_EVENT_DRIVEN=false`
  nothing nudges and the loop keeps its exact fixed `AI_DIRECTOR_POLL_SECONDS`
  cadence.
- [`predictive_ptz.py`](../backend/app/director/predictive_ptz.py) pre-recalls
  the PTZ preset for a role and points ATEM **preview** at that camera so the
  eventual take is instant and clean — it **never cuts** or autos, so nothing
  reaches the program bus. Config: `PTZ_PREDICTIVE_PREVIEW`.

### Phase 3 — service-end recognition + shutdown bundle

[`service_end.py`](../backend/app/director/service_end.py) arms on the
benediction (a `SERVICE_END_KEYWORDS` match or the `BENEDICTION` state), and once
the room stays quiet for `SERVICE_END_SILENCE_SECONDS` proposes the transition to
`POST_SERVICE`. `run_shutdown_bundle()` now **requests operator confirmation**
for permitted stream/record stops through the existing Assistant pending-token
workflow; it no longer stops either automatically. This applies even with voice
disabled. Blanking EasyWorship and homing cameras retain the existing behavior.
Config: `SERVICE_END_ENABLED`,
`SERVICE_END_KEYWORDS`, `SERVICE_END_SILENCE_SECONDS`, `SERVICE_END_AUTO_SHUTDOWN`.

### Phase 4 — the trust layer

[`autonomy.py`](../backend/app/director/autonomy.py):

- `LearningRecorder` writes every operator approval/rejection (and auto-execution)
  to production memory as a labeled outcome, so the retrieval-augmented context
  can surface "last time we were here, the operator overrode this."
  Config: `AI_DIRECTOR_LEARNING_ENABLED`.
- `AdaptiveConfidence` nudges the per-category confidence threshold from operator
  feedback — repeated rejections tighten a category. It only *tightens above* the
  policy base (the engine still enforces the base as a floor), bounded by
  `AI_DIRECTOR_ADAPTIVE_MIN`/`AI_DIRECTOR_ADAPTIVE_MAX` in `AI_DIRECTOR_ADAPTIVE_STEP`
  increments. Config: `AI_DIRECTOR_ADAPTIVE_CONFIDENCE`.
- `EvidenceFusion` requires the vision layer to corroborate a camera cut (a
  person is framed for the target role and the feed isn't black). *Missing* vision
  never vetoes — only *contradicting* vision does. Config: `AI_DIRECTOR_EVIDENCE_FUSION`.

  ## Voice Attention System

  Voice is a removable, operator-only notification observer under
  [app/voice](../backend/app/voice). It never imports production executors or adds
  LLM hardware tools. Existing event producers publish structured outcomes; the
  classifier and consequence-aware policy choose the final priority, not the LLM.
  Unknown event payloads cannot request speech through arbitrary `critical`,
  `priority` or `message` fields. No microphone-command interface is added.

  | Level | Meaning | Live attention-only behavior |
  | --- | --- | --- |
  | 0 | Successful actions, normal VAD/transcripts/decisions | Audit only |
  | 1 | Non-critical uncertainty, unknown event types | Audit and panel only |
  | 2 | Operator decision required with medium/high consequence | Speak |
  | 3 | Hardware/execution failure or state mismatch, livestream cache building (`LIVESTREAM_WARNING`) | Speak |
  | 4 | Stream/record failure, livestream stalled (`LIVESTREAM_CRITICAL`), policy violation, critical state loss | Immediate queue priority and headset tone |

  `LIVESTREAM_RECOVERED` resolves the matching livestream alert, so it is not
  repeated once the stream recovers ([livestream-health.md](livestream-health.md)).

  Confidence alone never triggers speech. `off` suppresses playback; `testing`
  also speaks level 1; `emergency` speaks critical only. Master mute suppresses
  **all** audio, including critical and test, without affecting production.

  ### Routing and persona

  `VOICE_ENABLED=false` is the safe installation default. Enabling requires
  configuration of an exact backend output device and host API plus onsite
  routing verification. The UI test is a queued hardware test, not proof of
  physical isolation. Browser audio is never used. Losing the named device fails
  playback instead of falling back to the OS default.

  **Current local status:** `LEVN LE-HS016 Superior` / `Core Audio` was detected,
  but physical isolation is **not verified**. Leave `VOICE_ENABLED=false` and
  `VOICE_ROUTING_VERIFIED=false` until the onsite check passes.

  `TTS_PROVIDER=piper` selects the default local open-source adapter; `disabled`
  is the alternative. Azure TTS is removed. Qwen/Ollama text generation is
  separate from Piper speech synthesis and does not generate the waveform.
  The provider-independent
  `TTSProvider.synthesize(text, voice_config, prosody)` returns bounded mono PCM
  WAV audio. The core validates format/length; `TTS_TIMEOUT_SECONDS=30` bounds
  synthesis. The Piper CLI child writes only a temporary WAV, never uses system
  playback, and is killed on mute/cancellation or timeout. Headset playback is
  a separate application path, not a Piper CLI side effect.

  `TTS_PIPER_MODEL_DIR=data/piper-voices` and
  `TTS_PIPER_VOICE=en_US-ljspeech-high` are the defaults. Install the model,
  matching ONNX JSON configuration and model card explicitly; no runtime download
  occurs. The deployment assets are ignored under `data/piper-voices`. Relative
  directories resolve against the process working directory; use one absolute
  directory when launching from either the repository root or backend directory.
  Empty `VoiceConfig.voice_id` (`VOICE_PERSONA__VOICE_ID`) uses `TTS_PIPER_VOICE`.
  A nonempty ID is an installed filename stem, not a path or URL, and requires
  matching `.onnx` and `.onnx.json` files inside the configured directory.

  The default stock US English female LJ Speech high model outputs **22,050 Hz**.
  Its [model card](https://huggingface.co/rhasspy/piper-voices/raw/main/en/en_US/ljspeech/high/MODEL_CARD)
  identifies the source dataset as public domain; the
  [Piper engine](https://github.com/OHF-Voice/piper1-gpl) is GPL-3.0. Review these
  separate terms before redistributing engine or voice assets. No custom voice
  cloning is provided. Persona warmth/conversational style is a preference, not
  a timbre guarantee. The default rate is 0.94, implemented using Piper length
  scaling. Prosody is model-specific and limited: pitch, expressiveness and
  breathiness metadata are not guaranteed controllable synthesis features.
  Operator names are reserved for critical alerts and explicit approvals, not
  every notification. See [local setup](backend-setup.md#operator-headset-voice-deployment)
  for dependencies, voice installation and the distinction between silent probes
  and physical routing acceptance.

  ### Queue, audit and failure isolation

  - Default aggregation is 5 seconds for non-critical events of equal priority.
    Critical events bypass that delay, preempt lower speech and never yield to
    lower priority. Available critical peers are aggregated. The dedicated headset
    tone precedes local synthesis; speech still depends on model/inference latency.
  - A 10-second cooldown suppresses repeat symptoms. Unchanged unresolved symptoms
    remain suppressed until the separate repeat interval (120 seconds), severity
    escalation or state change. Explicit Repeat bypasses deduplication, not mute.
  - Mute interrupts synthesis/playback and clears queued speech. On unmute only
    fresh unresolved level 3/4 conditions are eligible; stale/background alerts
    are not replayed. The default event age limit is 60 seconds and queue limit 100.
  - Each event stores its source, service ID when supplied, confidence/consequence,
    priority, text, speech outcome, mode, aggregation/cooldown, acknowledgement
    and feedback. PostgreSQL uses the application's SQLAlchemy infrastructure.
    A bounded private filesystem outbox retries database failures across restarts.
    Application structured logs also record events; storage saturation is visible
    in diagnostics and must be treated as an audit gap, not a successful write.
  - Mute/settings are session-local. Alerts are not automatically spoken on restart.
    Feedback is persisted for later evaluation; no production threshold is changed
    automatically from voice feedback.
  - TTS/audio errors become `VOICE_TTS_FAILURE` / `VOICE_PLAYBACK_FAILURE` in
    status and logs. They do not pause any production director. Alerts remain in
    the UI if sound fails. Metrics include counts by priority, suppression,
    acknowledgement/dismissal rates, response time, repeats and TTS/playback errors.

  ### Operator APIs and approvals

  `/api/voice` provides `GET /status`, `/config`, `/events`, `/queue`, `/metrics`;
  `POST /enable`, `/disable`, `/mute`, `/unmute`, `/repeat`, `/test`, `/config`;
  and `POST /events/{id}/ack` with acknowledgement/dismissal and optional feedback.
  Feedback values: `useful`, `not_useful`, `too_sensitive`, `too_late`, `correct`,
  `incorrect`. Acknowledging a notification **does not approve a hardware action**.

  `/ws/voice` shares the existing bus and sends initial status plus
  `voice_attention`, `voice_status`, `voice_queue`, `voice_acknowledgement` messages.
  The React dashboard reconnects and falls back to polling every five seconds.
  Routing configuration is server-owned and cannot be changed through the panel.
  Runtime mode/persona/cooldown updates are validated but not saved to the environment.

  High-risk notifications link to existing Assistant/Director review controls.
  `GET /api/assistant/pending` exposes pending descriptions/tokens, not arguments;
  the original confirm/cancel endpoints are the only approval executors. Stream,
  record, microphone mute, DSP takeover and preset overwrite still require explicit
  operator approval. Voice feedback never changes policy/security permissions.

  The application currently has no built-in authentication; use the deployment
  boundary described in [backend setup](backend-setup.md#operator-headset-voice-deployment).

  ### Manual Sunday acceptance

  These are **required onsite tests, not tests performed by the coding agent**:

  1. Verify headset-only wiring; monitor PA, ATEM program, stream and recording
    while requesting Test Voice. Only the operator must hear the test.
  2. Run a complete manual-mode service: normal cues, VAD, slides and decisions
    should remain silent. Assess voice warmth, pace, clarity and alert timing.
  3. Disconnect one camera; expect one warning. Repeat failures rapidly and
    confirm suppression; cause concurrent failures and confirm one grouped alert.
  4. Fail EasyWorship confirmation; expect one concise warning and visible item.
  5. Request a high-risk mixer/stream/record action; hear approval attention, verify
    no action occurs until existing confirmation is accepted; test cancel too.
  6. Mute during speech and while synthesis is pending; expect immediate stop.
    Confirm AI/cue operations continue. Unmute must not replay stale low alerts.
  7. Simulate unexpected stream/record failure; critical interrupts lower speech
    with a headset tone. Explicit intentional stops must not be called failures.
  8. Unplug headset, make local Piper model files unavailable, stop PostgreSQL
    and disable voice in turn; restore each dependency after its check.
    Production continues; UI reports errors. Verify audit outbox replay on recovery.
  9. Submit feedback, restart and confirm persistence. Verify deployment access
    controls protect both REST and WebSocket routes. Recheck routing after any
    device, OS or mixer change before marking the installation live-ready.

