# OMA-JAR Native Control Layer PRD

## 1. Goal
Give **OMA** (Omarchy voice-driven OS) fast, reliable, low-footprint "hands" to control the desktop—opening/closing apps, managing windows/workspaces, adjusting audio/display/media, typing text, pressing shortcuts, and performing pointer/clipboard actions—by replacing Python subprocess wrappers (`hyprctl`, `wpctl`, `busctl`, `wtype`) with a **Rust + C17 native control daemon** while preserving fail-closed operator safety and approval boundaries.

---

## 2. System Architecture

```
┌─────────────────────────────────────────────────────────────────────────┐
│                             User Session                                │
│                                                                         │
│  oma-voice@<uid>.service (Python)                                       │
│    │  os_propose / os_control (ask.sock / voice.sock, SO_PEERCRED)      │
│    ▼                                                                    │
│  oma-control-daemon (Rust + C17, <5 MB RSS)                             │
│    ├── SQLite journal.db + dispatch.lock + SHA-256 approval digests     │
│    ├── Hyprland IPC (.socket.sock + .socket2.sock live focus/windows)   │
│    ├── C17 Wayland shim (zwp_virtual_keyboard_v1, zwlr_virtual_pointer) │
│    ├── C17 PipeWire / sd-bus shim (libpipewire-0.3, MPRIS, logind)      │
│    └── Spawns thin GTK3/Quickshell confirmation dialog on mutation      │
│                                                                         │
│  oma-memory@<uid>.service (Python) ◄── opt-in outcome/recall (0600)     │
└─────────────────────────────────────────────────────────────────────────┘
```

### Component Ownership
| Component | Language | Role |
|---|---|---|
| `oma-supervisor` (`oma@<uid>.service`) | Rust + C17 (`libsystemd`) | PID 1 session gatekeeper (`logind` lock/sleep/session lifecycle) |
| `oma-control-daemon` | Rust + C17 (`wayland-client`, `xkbcommon`, `libpipewire-0.3`, `sd-bus`, `sqlite3`) | Socket broker, policy/digest/journal enforcement, native desktop execution |
| Confirmation UI (`palette`) | Python GTK3 (or Quickshell) | Out-of-process operator approval popup displaying exact target & payload |
| `omarchy_voice` (`oma-voice@<uid>.service`) | Python | Audio capture/AEC, Gemini Live, wake/stop detection, `os_propose`/`os_control` client |
| `jarvis_memory` (`oma-memory@<uid>.service`) | Python | Local memory vault & recall/outcome service |

---

## 3. Native Control Daemon (`native/`)

### 3.1 IPC & Socket Contracts
- **`$XDG_RUNTIME_DIR/oma-control/ask.sock`** (`0600`, dir `0700`): Interactive voice proposal broker (`{"op":"catalog"}` or `{capability, target, parameters}`).
- **`$XDG_RUNTIME_DIR/oma-control/voice.sock`** (`0600`, dir `0700`): One-shot pre-armed execution channel (`os_control`).
- **Authentication**: Same-UID `SO_PEERCRED` check + `O_NOFOLLOW` directory/socket pinning; max 8,192-byte single-line JSON frames.

### 3.2 Safety & Execution Invariants (Ported from `control_core`)
- **ActionRequest v1**: Strict schema validation, 120 s plan deadline (max 5 min), `authorizationRef == "operator"`, `recoveryPolicy == "inspect"`.
- **Approval & Idempotency**: `dispatch.lock` (`flock`) + SQLite `journal.db` reserving action ID and idempotency key before dispatch; SHA-256 approval digest bound to state path and emergency-stop generation.
- **Emergency Stop**: `stop` immediately increments the stop generation, revokes active grants, blocks new dispatches, and cancels in-flight execution.
- **Target Pinning**: Every `window.*` and `input.*` action resolves and pins `address`, `pid`, and `stableId` at plan time, and re-verifies identity + focus before and after execution.

### 3.3 Persistent Hyprland IPC
- Connects directly to `$XDG_RUNTIME_DIR/hypr/$HYPRLAND_INSTANCE_SIGNATURE/.socket.sock` (requests) and `.socket2.sock` (window/focus/workspace events) without spawning `hyprctl`.

---

## 4. C17 Native Shims (`native/`)

Verified available system libraries: `wayland-client` (`1.26.0`), `xkbcommon` (`1.13.2`), `sqlite3` (`3.54.1`), `libpipewire-0.3` (`1.6.12`), `libsystemd` (`262`), and `wayland-scanner`.

1. **Wayland Input (`wayland_input.c`)**:
   - **Keyboard (`input.type`, `input.key`)**: Uses `zwp_virtual_keyboard_v1` + `xkbcommon` keymap.
   - **Pointer (`pointer.click`, `pointer.scroll`)**: Uses `zwlr_virtual_pointer_v1` (explicit coordinates or pinned window).
   - **Fail-Closed Focus Fence**: Before and after injecting input, verifies `(pid, stableId, focused) == (pinned_pid, pinned_stable_id, true)` via Hyprland IPC. Never silently refocuses or dispatches to an unpinned window.
2. **Audio & Media (`libpipewire-0.3`, `sd-bus`)**:
   - Direct default sink/source volume and mute (`audio.volume`, `audio.mute`, `mic.volume`, `mic.mute`) and MPRIS (`media.list`, `media.state`, `media.set`) without `wpctl`/`busctl` subprocesses.
3. **Clipboard (`clipboard.write`, `clipboard.read`)**:
   - Background-safe Wayland selection handling (no `PIPE` FD inheritance hang), no clobbering of non-text clipboard items, and credential redaction on readback.

---

## 5. Capability Catalog & Voice Integration (`control_core/` + `voice_layer/`)

### 5.1 Capabilities
- **Existing (retained/ported)**: `app.list`, `app.inspect`, `app.launch`, `app.launch_on_workspace`, `workspace.switch`, `window.focus`, `window.close`, `window.move`, `window.float`, `window.fullscreen`, `window.maximize`, `window.position`, `window.resize`, `window.controls`, `window.control_focus`, `audio.state`, `audio.volume`, `audio.mute`, `display.brightness`, `media.list`, `media.state`, `media.set`, `service.*`, `package.*`, `network.*`, `file.*`, `browser.*`, `terminal.run`, `development.run`.
- **New Desktop "Hands"**:
  - `input.type` (R3): Printable text up to 512 chars, pinned `WINDOW` target.
  - `input.key` (R3): Allowlisted modifiers (`SUPER|CTRL|ALT|SHIFT`) + keysym, pinned `WINDOW` target.
  - `pointer.click` / `pointer.scroll` (R3): Bounded coordinates/button, pinned `WINDOW` or explicit desktop target.
  - `clipboard.write` / `clipboard.read` (R3): Bounded text, redacted readback.

### 5.2 Voice Proposal & Confirmation Wiring
- **Explicit Proposability**: Replace the blanket `'text' not in params` filter in `intents.py` and `broker.py` with a per-capability `voice_proposable` flag so `input.type` and `input.key` are exposed to `os_propose` while `file.create`/`file.edit` remain local-only.
- **Voice Layer (`turns.py`, `persona.py`, `desktop.py`)**: Add input verbs (`type`, `write`, `press`, `key`, `shortcut`, `paste`, `click`, `scroll`) to `_PROPOSAL_ENG` and update `os_propose` guidance. Note: launching a new app (`app.launch`) and typing into it (`input.type`) remain two separate turns because target-pinning requires the new window's `pid`/`stableId` to exist first.
- **Confirmation UI (`palette.py`)**: Display the pinned window (`class`, `address`, `pid`) and sanitized text/key preview in the GTK3 dialog before execution; only ordinary `app.launch` bypasses the popup.

---

## 6. Privilege Boundaries & Systemd Units
- **`oma@<uid>.service` (root)**: Only `logind` subscription and `StartUnit`/`StopUnit`; never touches audio, Wayland input, cloud keys, or vault data.
- **`oma-voice@<uid>.service` (user)**: Runs with `OMA_VOICE_MEMORY=1`, `OMA_VOICE_CONTROL=1`, `OMA_VOICE_PROPOSALS=1`.
- **`oma-control-ask.service` (user graphical session)**: Runs `oma-control-daemon` on `ask.sock` (`WantedBy=graphical-session.target`).

---

## 7. Non-Goals & Anti-Patterns Avoided (from `JARVIS-OS` Audit)
- No `wl-copy` `PIPE` FD hangs or unredacted clipboard leaks.
- No ungated `suspend`/`hibernate` or broken `approval_id`-less power confirmations.
- No unverified `"(verified)"` claims without post-action readback.
- No shell/Lua string interpolation of unvalidated window addresses, SSIDs, or process names.
- No autonomous multi-agent planners, screen-recording daemons, or global unconfirmed keylogging.

---

## 8. Phased Delivery & Verification
1. **Phase 1**: Scaffold `oma-control-daemon` + `wayland_input.c` under `native/` (sockets, `journal.db`, SHA-256 digests, Hyprland IPC, `input.type`, `input.key`, `audio.*`). Verify with `cargo test` and `cargo clippy`.
2. **Phase 2**: Wire `voice_proposable`, `input.type`/`input.key`, `turns.py`, `persona.py`, and `palette.py` confirmation UI. Verify with `control_core` `unittest` and `voice_layer` `pytest`.
3. **Phase 3**: Switch `oma-control-ask.service` to `oma-control-daemon` and run live voice E2E checks (`app.launch`, `input.type`, `input.key`, `window.close`, `audio.volume`).
