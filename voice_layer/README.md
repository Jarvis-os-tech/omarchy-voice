# OMA voice

OMA (pronounced “Oh-mah”) is a personal OS layer on Omarchy. It speaks as your operating system. By default, the standalone voice package does not inspect the screen, run commands or store conversations. It does not import or install the OS daemon. `omarchy-preview.wav` is an earlier generated English/Telugu introduction, not a microphone recording.

## Run here

With the voice package installed and your private key file configured, run `oma check` and then `oma` for a muted foreground session. No background service is required.

```sh
cd "$HOME/OMA-JAR/voice_layer"
source .venv/bin/activate
oma check
oma
```

The system controller runs as `oma-voice@<uid>.service` (managed by `oma@<uid>.service`). `oma enable` and `oma start` activate the running controller over its private control socket; cold control commands fail with an error referencing `oma@<uid>.service` and `oma-voice@<uid>.service`. `oma disable` disconnects the microphone and cloud session (muted) while keeping the controller available. `oma wake` (or `oma standby`) selects local wake mode. `oma restart` starts a fresh live conversation and reloads keys. `oma stop` sends the stop signal to the running controller (which systemd restarts under `Restart=always`). `oma toggle` switches between live and muted. `oma logs` reads `journalctl -u oma-voice@<uid>.service`. Check `oma status` for `stopped`, `muted`, `connecting`, `live`, `local wake` or `error`. Wait for `live` before speaking.

While live, say “OMA, stand by mode”, “go to standby”, or “stop listening”. Check `oma status` for `local wake`: the live session is closed and microphone audio stays on this device. Say “Hey OMA”, “Hello OMA”, or “Wake up OMA” (pronounced “Oh-mah”) and wait for `live` to resume. “Hey” alone won’t wake it. Use `oma disable` to turn off the microphone listener too. While live, microphone audio goes to Gemini, including nearby speech. Only enable with consent.

Say “OMA, pause” to hold the topic and “go on” to resume. “Stop” or “OMA, stop” cancels speech, **not** microphone access. Use `oma disable` to disconnect. In foreground mode (`oma`), Space toggles, W selects local wake, M mutes and Q quits. Default is muted. `--active` and `--wake` select foreground startup modes.

After “Hey OMA”, wait for `live` or the short acknowledgement. You can interrupt an answer with a new question. Brief acknowledgements such as “okay” let OMA continue. With speaker filtering active, it may wait for more speech before cutting an answer.

If a question gets no spoken answer, OMA asks Gemini for speech once without allowing another tool call. If the session stays silent, OMA reconnects and asks you to repeat instead of replaying your request. Check `oma logs` for “No spoken reply” or “Voice reply stalled”.

## Fresh Omarchy install

Use Python 3.12+ with PipeWire, its WebRTC AEC plugin, WirePlumber, `pw-record`, `pw-play`, `pw-cli`, `pw-dump`, `stdbuf` and `setpriv`. On Arch these come from the PipeWire audio stack, coreutils and util-linux. `pw-loopback` is needed for the device probe. Do not replace a working PipeWire setup.

```sh
cd "$HOME/OMA-JAR/voice_layer"
python -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[test]'
mkdir -p "$HOME/.local/share/omarchy-voice"
for model in vosk-model-small-en-us-0.15 vosk-model-spk-0.4; do
  curl -fSL "https://alphacephei.com/vosk/models/$model.zip" -o "$model.zip" &&
    unzip -n "$model.zip" -d "$HOME/.local/share/omarchy-voice"
done
oma check
```

Put `GEMINI_API_KEY` and optionally `GROQ_API_KEY` in a private file outside the repository. For example, in Bash:

```sh
install -d -m 700 "$HOME/.config/omarchy-voice"
(umask 077; touch "$HOME/.config/omarchy-voice/keys")
chmod 600 "$HOME/.config/omarchy-voice/keys"
${EDITOR:-vi} "$HOME/.config/omarchy-voice/keys"
oma check
oma
```

Use one `NAME=value` per line, with no shell expansion. For each provider the OMA launcher and service use the first populated source: owner-only `$OMA_ROOT/.env`, then `~/.config/omarchy-voice/keys`, then the process environment. `--env-file PATH` replaces both files. Use mode 0600. Voice reads only Gemini and Groq slots, not NIM or agent credentials. `oma check` validates local setup, not authentication or device links. `--source` and `--sink` select PipeWire node names or serials at launch.

The unnumbered key comes first, then `_1`, `_2`, … in numeric order. Empty and duplicate values are skipped. On a quota or invalid-key rejection, Gemini Live immediately tries the next key once per activation. The new connection cannot replay audio or pending actions. Keys in one project may share a quota. Groq retries only background reasoning with its own keys and honors each key’s cooldown. `oma restart` reloads keys and activates the microphone.

Install both [Vosk models](https://alphacephei.com/vosk/models) before running the offline tests. `OMARCHY_VOICE_MODEL` can select a different local English model directory; the speaker model belongs beside it. No audio model is fetched at runtime. Wake recognition uses a local pronunciation grammar, not a trained custom neural wake word. Missing models disable the respective local features, not Gemini conversation.

## Optional local memory

Memory is off unless the voice process starts with `OMA_VOICE_MEMORY=1`. Voice needs a running [Memory Core](../memory_core/README.md) service, not a local Python import. Get everyone’s consent before enabling it.

```sh
OMA_VOICE_MEMORY=1 oma --active
```

For systemd, check `Environment=` in `oma-voice@<uid>.service`. Its settings are separate from your shell. To opt out, remove or set `OMA_VOICE_MEMORY=0` in the unit and reload/restart systemd, or unset the variable for foreground use. Stop and start voice for changes to take effect. This does not delete records already accepted by Memory Core.

OMA checks which features are available when it connects and on each user turn. Activation openings adapt dynamically to local time and notable state changes without reciting a fixed feature checklist. These checks grant no permissions. For this login, `$XDG_RUNTIME_DIR/omarchy-voice/memory-state` keeps only the last memory status (`off`, `unavailable` or `connected`) in the private runtime directory.

When enabled, the bridge sends accepted input and output transcripts, not audio, over `$XDG_RUNTIME_DIR/oma-memory/service.sock`. Memory Core applies retention and privacy rules. The bridge cannot grant permission for sensitive data. Voice uses random conversation IDs and session-scoped speaker IDs, never an authenticated owner identity. Unlabelled voices can share one ID; nearby speech can still be captured. Mixed labels, provisional text, interrupted replies and turns over 4,096 characters per side can be dropped. Transcription is not proof of what was heard.

Gemini can use `recall` to retrieve eligible owner notes across conversations. Voice notes are limited to the current conversation. Up to three relevant non-sensitive excerpts can go to Gemini and be spoken aloud. Do not use this mode around anyone who should not hear them. No model write tool exists. The existing single writer sends `WHEN_IDLE` responses only for a current turn and playback generation. A correction, interruption, cancellation or reconnect discards obsolete lookups; provider selection and use of notes are not guaranteed.

Memory is best effort: each socket request has a 500 ms deadline for `recall` (5.5 s for `record` writes), with one write in flight and 16 queued. A full queue drops new records. Mute or shutdown cancels pending work, but cannot revoke a request already sent. Missing or busy services do not block speech. Check `memory_errors` and `memory_drops` in the final metrics, and confirm both services use the same runtime directory. `python -m pytest -q tests/test_memory.py` exercises a temporary socket with synthetic transcripts and PCM, including stalled service responses; it does not measure physical audio latency or contact a provider.

## Optional desktop control

With `OMA_VOICE_PROPOSALS=1`, OMA sends desktop commands to the local daemon through `os_propose` (`ask.sock`). This takes precedence over `OMA_VOICE_CONTROL=1` so Gemini cannot mistakenly send a command to the separate approval broker. The native daemon can act without a confirmation prompt. Only enable it where nearby speech is trusted.

Try “open ChatGPT”, “turn the volume down by ten percent” or “move this window to workspace three”. If the listener is unavailable, check `systemctl --user status oma-control-ask`. Updating the checkout does not update an installed voice wheel or restart the running controller.

With only `OMA_VOICE_CONTROL=1`, `os_control` is for one-shot preapproved plans through `voice.sock`. Neither route falls back to the other on failure.

The tool takes `capability` (required string), `target` (string, default `local`) and `parameters` (JSON object encoded as a string, default `"{}"`). For example, `{"capability":"window.move","target":"active","parameters":"{\"workspace\":3}"}` requests the already approved active-window move. Use `"3"` as the target for `workspace.switch` and the defaults for `desktop.state`. No command line, approval token or transcript is part of the protocol.

Voice accepts at most one request for a completed, non-overlapping user turn with a final transcript. It decodes `parameters` and sends just those three fields as compact, sorted UTF-8 JSON (no NaN or infinity, 8 KiB maximum) to `$XDG_RUNTIME_DIR/oma-control/voice.sock` after checking the peer UID. A write half-close ends the request. The broker closes its side after one JSON reply (4,096 bytes maximum). Only a status (`succeeded`, `blocked`, `failed`, `partial`, `unknown` or `cancelled`), an optional error code and selected numeric or boolean observations can reach Gemini, via `WHEN_IDLE`. An exact-match failure returns `{"errorCode":"request_denied"}`. No file contents, grants or raw evidence are returned.

A missing socket means separate approval is required. Losing the reply after sending means the outcome is unknown. Voice never retries an action. Corrections, stop, provider cancellation, disconnect and shutdown close pending exchanges and discard stale replies; they **cannot undo an action already dispatched**. Check the local outcome before asking again.

## Audit and architecture

OMA runs `omarchy_voice.__main__` from this package. The MIT-licensed upstream `voice/{echo,playback,speech,standby,persona}.py` supplied the reference for PipeWire audio, playback fences, Silero gating, local wake detection and conversational style. You don’t need an upstream checkout.

```mermaid
flowchart LR
  Controls[Keyboard / private socket] --> Scope[__main__ and runtime: session lifetime]
  Wake[Local wake detector] --> Scope
  Scope --> C[Coordinator: turns, interrupts and jobs]
  C --> P[Playback: single writer]
  C --> L[Gemini Live adapter]
  C --> G[Groq HTTP adapter]
  G -->|text result only| C
  L -->|events| C
```

```mermaid
flowchart LR
  Mic[Selected microphone] --> AEC[48 kHz WebRTC AEC and suppression]
  Sink[Selected sink] -->|monitor reference| AEC
  AEC --> PCM[PipeWire 16 kHz float / limiter / PCM16]
  PCM --> VAD[Silero and residual echo check]
  AEC -->|standby only| Wake[Local Hey OMA]
  VAD -->|active only| Q[15 x 20 ms frames]
  Q --> Live[Gemini WSS]
  Live -->|24 kHz PCM16| C[Coordinator]
  C -->|accepted chunks| Player[Bounded pw-play writer]
  Player --> Sink
```

`omarchy_voice/audio.py` owns session-specific AEC nodes and checks both links. There is no raw-mic fallback. `speech.py` detects speech without shutting capture off during playback. `turns.py` combines overlap, duration, energy, punctuation, hesitation, transcript and previous pauses. The local endpoint sends a hybrid VAD hint; Gemini still interprets the original audio. `persona.py` sets speech style and contextual behavior, without canned fillers.

`coordinator.py` owns local turn and response counters, speaker generation changes, suspended topic and the current reasoning call. Active capture, speech, playback and background work are independent. `providers.py` has one WebSocket writer and an independent reader. Groq accepts one self-contained question, not a microphone stream, and returns notes through Gemini `WHEN_IDLE`. Providing a Groq key permits sending model-selected question text to Groq; do not speak secrets. New calls, cancellation IDs, replacement and shutdown invalidate old results. Only the coordinator queues speech. The playback writer kills a canceled process, clears its backlog and fences in-flight writes. A 30 s / 3,000-item output limit truncates excess generation rather than losing the microphone. Input overflow ends the connection instead of replaying late speech.

`runtime.py` retries transient failures up to three times. A valid in-memory Gemini handle keeps the session and eligible pending work. An unfinished correction cancels pending work. Without a handle, the last safe topic can seed the new connection, but not full history, old audio or tool calls. Mute or stop drops conversational state. Voice writes no recording or transcript files; the optional local memory service has separate retention rules. Provider retention depends on account terms.

`local.py` uses the first sufficiently long speech sample as a session-only similarity reference. It down-prioritizes quieter dissimilar speakers after about three seconds. This cannot isolate simultaneous voices or prevent all TV speech. Say “include my friend” to allow other speakers, then “only listen to me” to return. The reference is never saved or used for authentication. Short interruptions and wake phrases can come from anyone nearby.

## Capability matrix

| Area | Native service | Local implementation | Limits |
|---|---|---|---|
| Voice | [Gemini 4 Live](https://ai.google.dev/gemini-api/docs/models/gemini-4-live), v1beta API key, stateful WSS, streaming 16 kHz in / 24 kHz out, mono PCM16 | Device rate conversion, echo reference and limiter | Not voice cloning; acoustic quality depends on hardware |
| Turns | [Live VAD, transcripts and interruption](https://ai.google.dev/gemini-api/docs/live-guide) | Early endpoint, acknowledgment policy, replacement, one suspended topic and explicit clarification | Transcripts can lag. Generation can end on “okay”; committed audio continues, seamless continuation isn't guaranteed. Speech onset is not semantic confirmation. |
| Language and expression | Native language switching and proactive audio | Pacing cues based on duration and relative vocal energy, English/Telugu turn cues and corrections | Accent and tone are probabilistic. Explicit preferences override delivery suggestions. |
| Audio isolation | [PipeWire WebRTC AEC](https://docs.pipewire.org/page_module_echo_cancel.html) | Noise suppression, high-pass, adaptive peak limiting, residual correlation, local VAD and speaker similarity | Not source separation. A bystander can still trigger speech. |
| Reasoning | [Nonblocking Live tools](https://ai.google.dev/gemini-api/docs/live-tools), [Groq GPT-OSS 20B](https://console.groq.com/docs/model/openai/gpt-oss-20b) via HTTPS bearer chat completions | Cancellable async callable, result held until idle, Groq 429 cooldown | Groq requires its own valid API key. Local cancellation cannot guarantee remote compute stops. No second speaker or autonomous actions. |
| Session | [Compression, GoAway and resumption](https://ai.google.dev/gemini-api/docs/live-session) | Sliding window, bounded retries, clean mute | Socket rotation and session limits depend on the provider. [Gemini quotas](https://ai.google.dev/gemini-api/docs/rate-limits) and [Groq limits](https://console.groq.com/docs/rate-limits) apply. |

Gemini 4 Live is the real-time conversational and speech-generation engine. The default, lowest-latency mode is used for ordinary questions. Groq is a separate, optional background reasoner; valid credentials are required for it.

## Reproduce and measure

```sh
cd "$HOME/OMA-JAR/voice_layer"
py="$PWD/.venv/bin/python"
keys="$HOME/.config/omarchy-voice/keys"
"$py" -m pytest -q tests
"$py" tests/benchmark.py
"$py" tests/pipewire_probe.py
# Opt-in, billable Gemini calls. Synthetic input only; no hardware mic.
"$py" tests/benchmark.py --live 3 --env-file "$keys"
"$py" tests/live_speech.py --env-file "$keys"
```

The PipeWire probe uses isolated virtual pairs to exercise AEC links, concurrent capture and playback, 20 cancellations, natural drain and cleanup. The greeting probe uses the production voice prompt and checks both audio and transcription. The following figures are historical measurements in milliseconds, not guarantees for a new voice, network or machine.

| Measurement | n | p50 | p95 | p99 |
|---|---:|---:|---:|---:|
| Synthetic frame preprocessing | 200 | 0.123 | 0.262 | 0.313 |
| Queue cancel dispatch | 200 | <0.001 | 0.001 | 0.003 |
| Virtual capture read (20 ms frame) | 133 | 20.332 | 21.237 | 21.478 |
| Virtual enqueue to first write | 21 | 9.117 | 17.389 | — |
| Virtual cancellation to player exit | 20 | 0.904 | 1.653 | — |
| Earlier Gemini 4 Live greeting to first audio | 1 | 440 | — | — |
| Earlier local speech-end detection | 1 | 401 | — | — |
| Earlier endpoint to first Gemini audio chunk | 1 | 621 | — | — |
| Earlier speech-end to first response audio | 1 | 1,022 | — | — |

`reply_ms` ends when the first accepted PCM arrives, not when sound leaves the speaker. `playback_ms` measures time to the first write. `stop_ms` measures player exit after cancellation, not recognition latency. `detector_frame_ms` measures processing of the matching frame only. The 10,000-turn check covers bounded metric retention, not a long-running call. Measure physical echo, speaker tail and naturalness separately.

## Manual acceptance checklist

Run with consent in a quiet room, then repeat on speakers with realistic noise. Record counts, failures and terminal metrics, not private audio. These are human checks, **not** claims of passing all scenarios.

| # | Trial | Pass condition |
|---|---|---|
| 1 | Ask two linked questions | Second answer uses the first turn's context. |
| 2 | Speak while a story plays | New speech is heard without toggling the mic. |
| 3 | Softly say “hmm”, “okay”, “right” | No unnecessary cutoff or repeated opening. |
| 4 | Say “OMA, stop” mid-reply | Silence; distinguish recognition delay from player stop. |
| 5 | “Forget that, explain rain instead” | No old audio or automatic return. |
| 6 | “Quick question, what does orbit mean?” | Brief answer, then the earlier topic resumes once. |
| 7 | Interrupt ambiguously: “What about that?” | Asks rather than assuming which topic to keep. |
| 8 | “Firefox, actually no, Chrome” | Discusses Chrome, never opens an app. |
| 9 | “Let me think…” pause 1–3 s | No premature substantive reply. |
| 10 | “What if the…” then finish | Waits for the rest or asks for clarification. |
| 11 | Tell a long personal story, then ask a short question | Acknowledgments fit real pauses, no periodic filler. |
| 12 | “నాకు ఈ concept explain చేయి” | Natural mixed-language answer. |
| 13 | Repeat with different regional pronunciations | Correct meaning without caricature. |
| 14 | Have a bystander speak, then invite them | Ignores side talk and includes the invited guest. |
| 15 | Repeat with TV, music and a fan | No replies to background content. |
| 16 | Raise speaker volume moderately | No feedback loop; near-end speech remains intelligible. |
| 17 | Ask the same thing calmly and urgently | Pace adapts without claiming to know feelings. |
| 18 | With Groq configured, ask a complex comparison, then a short question | Conversation continues; result delivered once at idle. |
| 19 | Correct that comparison while pending | No obsolete conclusion. |
| 20 | Interrupt connectivity in a test session | Bounded recovery or visible mute, no old PCM replay. |
| 21 | Disconnect a selected USB mic | Capture stops; no silent rerouting. |
| 22 | Use an invalid test key; exercise 429 via tests | Redacted status, no retry storm. |
| 23 | Converse for 30+ minutes | Track RSS, reconnects, stale speech, latency and underruns across socket rotation. |
| 24 | Mute, select wake, say “Hey” alone, then “Hey OMA” and quit | Only the complete phrase activates voice. Check PipeWire streams and terminal state; no capture after mute/quit and no standby upload. |
