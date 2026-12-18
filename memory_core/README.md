# OMA Memory Core

Local Python 3.12+ service for Linux. One private Markdown vault, no daemon dependency on Obsidian, no network database, no model download. The local service needs no provider keys. An optional NVIDIA NIM job adds cited highlights to consolidated days. Memory never runs a remembered command or schedules an intention.

## Install and use

Run from this directory. The supplied user unit expects the checkout at `~/OMA-JAR/memory_core`; adjust `WorkingDirectory` if moved. No pip install is required. The default vault `~/OMA-Memory` must be absent, empty and private, or already managed by this service. Its parent must exist. **Do not point this at a populated vault.** `OMA_MEMORY_VAULT` (unit Environment or foreground environment) or `serve --vault PATH` selects another dedicated directory.

Upgrading an existing installation? Stop voice, the summary timer and the memory service first. Move `~/JARVIS-Memory` to `~/OMA-Memory` and `~/.config/jarvis-memory` to `~/.config/oma-memory` if present. Never merge or overwrite existing directories. Keep the old vault path if you explicitly set `OMA_MEMORY_VAULT` and grant the service write access there. The first open upgrades the managed v1 marker in a transaction. Restart the service, check `oma memory status`, then resume the timer and voice. Use either the system supervisor or these standalone user units, not both.

```sh
systemctl --user enable --now "$PWD/oma-memory.service"
python -m oma_memory status
python -m oma_memory interact
```

`interact` reads one line on stdin. Try `I prefer Python for automation`, `What do I prefer for automation?`, `show trash`, `forget automation`, `restore <memory_id>`, `edit <memory_id> to I prefer Julia for automation`, `sources for <memory_id>`, `summarize YYYY-MM-DD`, `delete permanently <memory_id>`. Use the exact ID for destructive operations. Local text commands use a limited grammar; unmatched statements are captured as data. Do not put private text in shell history. Open the vault as a folder in Obsidian for viewing. Do not let other tools edit managed notes. The service works offline without opening Obsidian.

To run in the foreground instead, stop the unit and run `python -m oma_memory serve`. `systemctl --user disable --now oma-memory.service` turns off startup and stops it; no vault content is removed.

### NVIDIA NIM daily highlights

The local service remains Unix-socket-only. A separate user timer checks at two minutes past each hour and processes at most one eligible past day per run, newest first. The worker reads only the `NVIDIA_NIM_API_KEY` or numbered `NVIDIA_NIM_API_KEY_1`, `_2`, … entries from the owner-only regular file at `OMA_MEMORY_NIM_KEYS` or `~/.config/oma-memory/keys` (mode 0600, no shell expansion). It uses the first populated slot, trying the next only on authentication failure. No retries on rate limits or redirects. Never keep provider keys in this checkout.

```sh
systemctl --user link "$PWD/oma-memory-nim.service"
systemctl --user enable --now "$PWD/oma-memory-nim.timer"
systemctl --user start oma-memory-nim.service
systemctl --user list-timers oma-memory-nim.timer
journalctl --user -u oma-memory-nim.service -n 10
```

Enabling the timer authorizes outbound text to `integrate.api.nvidia.com` for [Nemotron](https://integrate.api.nvidia.com/v1/models) summaries. Only the text of screened, active, ordinary owner statements is eligible, up to 48 records and 16,000 UTF-8 bytes per day. Voice, replies, third-party identities, sensitive records (even after local consent), identity and education slots, research and tool outputs are excluded. Provider input is numbered locally; no vault path, durable ID or credential appears in the prompt. Screening is heuristic: explicitly mark sensitive content. Provider retention and charges are outside the vault's control.

`summary_job` snapshots an already consolidated day. `summary_result` requires that day's revision and a bounded list of classified highlights with valid source numbers. Local checks reject stale, unsafe or unsupported output. Checks for shared terms and numbers cannot prove a paraphrase true. The new section is labeled as inference, linked to the underlying records, never promoted to facts or commands, and removed on source changes. Read it with `summarize YYYY-MM-DD`. Failure leaves local consolidation intact; inspect the worker journal for authentication, HTTP, timeout or validation errors. `days_pending_review` includes days not yet screened. With no eligible day the worker makes no external call.

To stop further requests, run `systemctl --user disable --now oma-memory-nim.timer` and `systemctl --user stop oma-memory-nim.service`. The offline memory service stays available. Neither unit starts Voice or uses audio devices.

### Voice

The sibling `../voice_layer` uses a private socket. With everyone’s consent, set `OMA_VOICE_MEMORY=1` in the voice service environment and restart that service, or use `OMA_VOICE_MEMORY=1 oma --active` in the foreground with no other controller running. Remove the flag and restart to opt out. This enables local transcript capture and sending selected ordinary memories to Gemini. Gemini already receives live audio when Voice is enabled. No secret filter here can protect what you speak to a provider. The memory unit starts neither the microphone nor a provider.

Voice captures accepted input and output transcripts, not hidden reasoning, raw audio or provider keys. The 16-event outbox drops overflows; writes are best effort on disconnect or mute. The only model tool is read-only `recall`. [Gemini Live function calling](https://ai.google.dev/gemini-api/docs/live-tools) uses `NON_BLOCKING` declarations and named `FunctionResponse` via the existing sole writer at `WHEN_IDLE`, not system-prompt mutation. New turns, generation changes, cancellation and corrections invalidate pending results. The bridge uses a 500 ms deadline. A provider can decline to call the tool. An unverified speaker is never automatically the owner. Session-scoped voice facts can be shared only in that session; ordinary local owner statements can also be recalled. Speaker labels can be missing or wrong. Use the trusted local interface for durable owner corrections, consent, trash and recovery, not a spoken approval.

## Audit and architecture

Local baseline: `memory_core` contained just `memory_prd.txt`. The MIT Python sibling's `runtime.py` owns reconnection and mute; `coordinator.py` owns interruptions, turns and playback fences; `providers.py` owns Gemini Live and optional Groq reasoning. Those are the integration points, not the PCM callbacks. It had no local durable transcript sink. The inspected [upstream OS](https://github.com/Jarvis-os-tech/JARVIS-OS) describes SQLite, vectors and Obsidian sync under `memory/`. That second durable authority is deliberately not imported. Its GitHub license metadata and README disagree; no upstream OS implementation was copied. Host audit: Omarchy 4.6, Hyprland, Python 3.14, Obsidian installed, 7.4 GiB RAM. Python stdlib matches Voice's supported runtime, supplies peer credentials, file locks, async IPC, Unicode and hashing, and avoids a heavy NLP stack at login.

Reference review: links identify the code or skill examined. Licenses are upstream metadata, not a legal clearance. Costs are architectural, not measured installations. All adaptations are independent implementations; no package, third-party skill or license-bearing source was vendored.

| Reference / license | Verified pattern adopted | Dependencies, cost and boundary rejected |
|---|---|---|
| [Mem0](https://github.com/mem0ai/mem0/blob/main/mem0/memory/main.py), Apache-2.0 | Identity-scoped validation, add/update/search, fact matching | Python model/vector clients and persistent stores; high integration cost, embedding disclosure |
| [OpenViking](https://github.com/volcengine/OpenViking/blob/main/openviking/retrieve/hierarchical_retriever.py), AGPL-3.0 | Hierarchical selection, abstracts before details | Separate context server, generated directory layers, model and storage overhead; no AGPL code reuse |
| [AgentMemory](https://github.com/rohitg00/agentmemory), Apache-2.0 | Hook-driven capture, scrubbed events, replay semantics (`src/index.ts`, `benchmark/`) | Node/MCP/REST server and viewer, separate local state and plugin privileges; high cost, no automatic hook install |
| [Cognee](https://github.com/topoteretes/cognee/blob/main/cognee/tasks/graph/extract_graph_from_data.py), Apache-2.0 | Graph extraction, duplicate-node handling, provenance | Python/Pydantic, model pipeline, graph/vector storage and provider exposure; high cost |
| [Graphiti](https://github.com/getzep/graphiti/blob/main/graphiti_core/edges.py), Apache-2.0 | Typed episode/entity edges, validity versus observation | Python graph drivers, Neo4j or other backend and embedding work; avoid independent graph and credentials |
| [QMD](https://github.com/tobi/qmd/blob/main/src/store.ts), MIT | Local document candidates, multiple signals, reranking | TypeScript SQLite/vec, llama.cpp model files, RAM and CPU; no SQLite index or model server |
| [Official Obsidian skills](https://github.com/obsidianmd/obsidian-skills/tree/main/plugins/obsidian/skills), MIT | Markdown properties and wikilinks, graph navigation | Low-cost text conventions; CLI and headless writers bypass ownership. Bases/Canvas not required for direct links |
| [Community skills](https://github.com/tpitsunov/obsidian-skills), MIT | `smart_tagger`, `broken_link_healer`, `orphan_connector` inspire tags and integrity checks | Low-cost notes, some Python/agent workflows; no guessed link repair, network credentials or arbitrary skill execution |
| [Local REST](https://github.com/coddingtonbear/obsidian-local-rest-api/blob/main/src/serverBinding.ts), MIT | Evaluated only as a transport alternative | TypeScript plugin and HTTP(S) listener require running Obsidian, API access and another mutation surface. Direct files suffice |

```mermaid
flowchart LR
  V[Voice turns] --> B[Opt-in async bridge]
  B --> S[Private Unix socket]
  O[Local owner CLI] --> S
  A[Tool and research clients] --> S
  S --> W[Single serialized worker]
  W --> P[Policy and extraction]
  P --> T[Vault transaction]
  T --> M[Obsidian Markdown]
  M --> I[Rebuildable RAM index]
  W --> I
  I --> B
```

```mermaid
flowchart TD
  E[Validated event] --> F{Screen}
  F -->|Secret or hostile| X[Reject]
  F -->|Unclear identity| Q[Clarify]
  F -->|Sensitive| C[RAM consent queue]
  C -->|Deny or timeout| X
  C -->|Approve locally| D[Extract and compare]
  F -->|Ordinary| D
  D --> R[Raw day and typed note plus graph]
  R --> J[Validate, stage, commit, publish]
  J --> H[Local midnight or startup]
  H --> L[Deduplicated summary with stable IDs]
  L --> J2[Validate, commit summary, retire raw]
```

```mermaid
stateDiagram-v2
  [*] --> Active
  Active --> Superseded: clear change
  Active --> Deleted: forget
  Superseded --> Deleted: explicit forget
  Deleted --> Active: revalidate and restore
  Superseded --> Active: no conflicting successor
  Superseded --> Purged: expiry or explicit purge
  Deleted --> Purged: expiry or explicit purge
  Purged --> [*]
```

**Storage.** `Daily/YYYY/MM/YYYY-MM-DD.md` holds timestamp-ordered authorized events, including replies and observable outcomes. Feature extraction happens on intake, not solely at midnight. A single `mem_<uuid>.md` sits under its primary category (`Episodic`, `Semantic`, `Procedural`, `Personal`, `Prospective`, `Reflective`) with multiple types as needed. `Entities/` contains stable target notes. Directed relationship triples live on the supporting note, not in a competing graph file. `Trash/` contains recoverable versions. `System/Schema/` identifies the vault, `System/Transactions/` holds decisions and staged files. `Relationships`, `Graph`, `Context`, `Templates`, `System/Lifecycle` and `System/Policies` reserve the PRD layout; live graph and context are computed, not exported as stale copies.

**Schema v1.** YAML properties use JSON flow values and one property per line. An indented Markdown block contains retained text. Required: `memory_id`, `memory_types`, `title`, `speaker_id`, `subject_id`, `conversation_id`, `turn_id`, `source_type`, `source_refs`, `observed_at`, `created_at`, `updated_at`, `valid_from`, `valid_until`, `verification_status`, `confidence`, `sensitivity`, `status`, `version`, `key`, `tags`, `entities` (ID to label), `edges` (from, type, to), `supersedes`. Optional: aliases, reply, tool, action, environment, outcome, result, error, evidence, applicability, lesson, URL, intention status, `change_kind`, `last_observed_at`, `deleted_at`, `purge_after`, `restored_at`, `edited_at`. Times are offset-aware, normalized to UTC; daily files follow the host timezone. An edge inherits its note's validity, confidence and evidence. IDs, not day filenames or display names, resolve links.

**Identity and learning.** Match within subject, source and speaker. Names are aliases, not account identifiers. A duplicate requires matching normalized claim and scope, including the activity environment; replays reuse the event ID. A clear current slot (e.g. education) supersedes the previous value. Hypotheticals and uncertainty do not replace a profile. `as_of` queries use half-open validity intervals while superseded records remain recoverable. Explicit deletions disable historical access too. Repeated methods combine evidence; `experience` compares observed success and failure counts for the same tool and environment with a smoothed success rate. This is advice, not permission. A model, tool or website cannot execute policy changes by providing a string.

**Read path.** RAM holds recent conversation windows (up to ten per thread, up to 128 threads), inverted terms, entity aliases and adjacency. Relevant recent context can short-circuit broader retrieval. Exact terms and a small English/Telugu concept dictionary supply candidates; relation cues expand the graph. Time, entity, confidence, source reliability, category and conversation affect ranking. L0 title, L1 short extract or L2 retained details are assembled on demand, with duplicate suppression and estimated text-token limits. Invalidating a record removes its postings and working references. `research_needed` signals insufficient/freshness-sensitive results; the caller decides what public question to send. There is no automatic private-context upload or research executor here.

**Transactions.** A Linux directory lock excludes other service writers. The worker stages the entire mutation, fsyncs payloads and a checksum manifest, renames the decision to `commit`, installs writes before removals, fsyncs directories and then retires the journal. Publication to the index follows disk commit. Recovering a decided transaction checks each staged or already-installed file and completes it idempotently. A pre-decision failure leaves the original files authoritative. External readers such as Obsidian can briefly see intermediate files; only service reads are serialized. No automatic destructive repair. Day rollover runs on startup and about every 15 seconds, not just at midnight. It validates source links, removes filler, groups duplicate events into titled extracts and links back to exact retained details. A forget or supersession rewrites affected days and removes unreferenced graph targets. Seven days after removal the sweeper purges the recoverable note. A content-free event receipt prevents replay. This is not forensic erasure or deletion from third parties, backups or unrelated independent statements.

## Local protocol

The owner UID is the trust boundary. `$XDG_RUNTIME_DIR/oma-memory/service.sock` is owner-only and checks Linux peer credentials. Do not give untrusted plugins access under this account. One UTF-8 JSON object plus newline per connection, up to 64 KiB each direction. `python -m oma_memory request` reads a single JSON object from stdin. Result: `{"ok":true,"result":...}` or `{"ok":false,"error":"..."}`. Example requests (one at a time):

```jsonl
{"op":"record","event":{"event_id":"example_1","source_type":"user","text":"I work on OMA"}}
{"op":"record","event":{"event_id":"example_2","source_type":"tool","tool":"builder","action":"make test","text":"Checked build","outcome":"success","environment":"arch","result":"Tests passed"}}
{"op":"search","query":"OMA","level":2,"budget":512}
{"op":"graph","entity":"owner","depth":2}
```

`record.event` requires `text`. Optional strings: `event_id` (supply a stable opaque ID for retries), `conversation_id`, `turn_id`, `speaker_id`, `subject_id`, `source_type` (`user` default owner, `voice`, `assistant`, `agent`, `tool`, `document`, `research`), `observed_at` (ISO with offset), `reply`, `tool`, `action`, `environment`, `outcome` (`success`/`failure`), `result`, `error`, `url`, `intention_status` (`proposed`, `confirmed`, `pending`, `completed`, `canceled`, `expired`), `sensitivity` (`ordinary` or `sensitive`). Use opaque IDs up to 96 letters/digits/underscores/hyphens, not private text. Values up to 4096 characters. Never submit raw secrets, hidden reasoning or arbitrary tool dumps.

| `op` | Input beyond `op` | Result |
|---|---|---|
| `record`, `update` | `event`; update also `memory_id`, current `version` | ADD, MERGE, UPDATE, SUPERSEDE, NO_CHANGE, REJECTED or REQUEST_CONFIRMATION; IDs when applicable |
| `link` | `event_id`, `from_id`, `relation`, `to_id` (existing entities) | Typed linked memory or refusal |
| `pending`, `consent` | `event_id`; consent requires boolean `allow` | Local RAM preview with expiry, or accepted/discarded candidate |
| `search`, `recall` | `query`; search supports `conversation_id`, ISO `as_of`, `level` 0–2, `budget` 1–8192, `limit` 1–100, `hybrid`; recall requires conversation and turn IDs | `items`, `research_needed`; recall enforces external sharing restrictions |
| `working` | `conversation_id`, optional `query`, `budget` | Recent context rows |
| `graph`, `entity` | `entity` label or ID; graph optionally `depth` 1–4, `limit` 1–100, `as_of` | Edge rows, or identity with aliases/null |
| `details`, `provenance` | `memory_id` | Full retained note or source fields |
| `experience` | `tool`, `environment` | Ranked methods with evidence and counts |
| `forget`, `restore`, `edit_trash`, `purge` | `memory_id`, optional `version`; edit requires `text` | Lifecycle operation or conflict; purge requires trash |
| `list`, `trash` | optional `offset` | Up to 50 record headers |
| `daily`, `consolidate` | local `day` YYYY-MM-DD; daily optional character `offset` | Daily content page or consolidated path; only past days can consolidate |
| `status`, `maintain` | none | Health, counts, pending IDs and latest timings; or purge count and current day |
| `interact` | `text` (trusted local owner only) | Command-dependent result |

One worker, at most 32 queued/running jobs, 48 connections. Read frames within 1 s. The service allows 250 ms for `recall`, 5 s for other requests. Expired queued work is skipped. Disconnecting discards the response, not a running transaction. Check status and retry an uncertain event with **the same ID**. Version conflicts, stale updates, unknown IDs and invalid bounds fail closed. Reads can update disposable focus, not durable facts. Retry lifecycle operations only after checking current state. Request smaller pages or budgets if a response exceeds the frame limit.

## Security, recovery and limits

Directories are 0700, files 0600; unsafe paths, linked managed notes and conflicting writers are rejected. The service has no network listener. The unit restricts sockets to Unix, disables core dumps and prevents privilege gain. Markdown is plaintext: use an encrypted home/disk and trusted Obsidian plugins. Same-UID processes, swap, synchronizers and backups are not isolated by file modes. Secrets and hostile instructions are rejected by rules, not guaranteed detection. Explicitly flag sensitive content. Consent waits in RAM for at most five minutes or until restart, bounded to 32 requests. Inspect locally with `show pending requests`, `inspect <event_id>` and `approve <event_id>` or `deny <event_id>`. Consent never authorizes credentials.

- Check `python -m oma_memory status`, `systemctl --user status oma-memory` and `journalctl --user -u oma-memory -n 20`. A blocked startup or integrity failure emits a generic journal/desktop alert, never transcript text. For an unreachable service check the user runtime directory, service working directory and permissions. Do not open a TCP port.
- For interrupted transactions: stop the unit, inspect free space, ownership, vault and `System/Transactions/` locally. **Only when ready to finish the decided transaction**, run `python -m oma_memory recover` against the same vault, then restart the unit. This removes abandoned pre-decision staging, finishes committed changes and runs due maintenance including expiry. Do not delete the journal. If schema, link or checksum checks fail, keep the service stopped and restore a consistent trusted copy yourself. No backup management is included.
- Rule-based extraction handles known phrasing, not arbitrary multilingual discourse. A compound turn is one recoverable record. No general embeddings, free-form translation, high-assurance DLP, voice authentication, automatic external research or training. Relevance and token counts are estimates. RAM use and cold start grow with retained notes and receipts. Raw day rewrites and same-day checks grow with conversation length. No always-on microphone, automatic third-party skills, autonomous scheduling or execution.

## Reproduce

```sh
python -m unittest discover -s tests
for size in 1000 10000 100000; do python benchmark.py --size "$size" --iterations 100; done
python profile_vault.py --events 100
# From this directory, with the sibling's dependencies installed:
PYTHONPATH=../voice_layer python -m pytest -q ../voice_layer/tests/test_{memory,conversation,controls,transport}.py
```

The first command uses isolated temporary vaults. The real bridge test requires the sibling checkout. `benchmark.py` measures generated in-memory records, not opening 100,000 files. `profile_vault.py` measures actual file writes, rollover and cold reload. Live audio quality, cloud behavior, long-running operation and large real-world vaults require separate validation with the owner's consent.

### Host measurements

Synthetic in-process records, 100 warmed iterations per size, three query templates per iteration. Times in milliseconds; peak RSS includes the generated records, index and interpreter. Working / keyword / hybrid targets are 5 / 50 / 300 ms p95.

| Records | Working p95 | Keyword p95 | Hybrid p95 | Build | Peak RSS KiB | CPU seconds |
|---:|---:|---:|---:|---:|---:|---:|
| 1,000 | 0.020 | 0.131 | 0.212 | 9.9 | 28,456 | 0.093 |
| 10,000 | 0.040 | 1.973 | 2.095 | 105.0 | 46,952 | 0.757 |
| 100,000 | 0.034 | 3.012 | 2.955 | 1,063.5 | 229,152 | 2.420 |

At 100,000 records the concept-candidate, graph, rerank and context assembly p95s were 1.174, 0.075, 1.118 and 0.031 ms respectively. Mean assembled text was 131 estimated tokens. The expected first result was returned for all generated English, Telugu and mixed-language probes. These repetitive probes test specific concepts, not open-domain accuracy.

In a separate 100-event temporary vault, write p95 was 3.08 ms, consolidation took 1.56 ms and reload took 19.37 ms. Markdown totaled 217,551 bytes before and 178,857 after rollover. Peak RSS was 28,436 KiB, CPU time 0.224 s and working text 510 estimated tokens. Both benchmarks made zero external API calls. Neither measurement includes live audio or network latency.
