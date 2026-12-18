# OMA · Linux control

**Upgrading?** If `jarvis-control` still exists under `$XDG_STATE_HOME` (default `~/.local/state`), OMA refuses to open a journal with `state_migration_required`. Stop all control processes, back up the state and rename the entire private directory to `oma-control`. If both directories exist, back up and reconcile both before retiring the old path. Never overwrite a journal: it holds the emergency stop, cancellations and dispatch history. Review plans again after the move because approval digests include the state path.

```sh
python3 control.py
```

See the current Hyprland workspace, focused window (`>`) and window addresses. No titles, screenshots or input capture. Run as your desktop user, not root. The control CLI requires Linux and Python 3.11+. No pip dependencies, account, daemon or model required for local use.

```sh
oma control status
oma control list                              # live capability manifest
oma control map                               # read-only session/desktop map
oma control map device.state hardware.state
oma control call workspace.switch 2           # asks locally before any change
oma control call audio.state                  # read-only capability call
oma control call "switch to workspace two"    # supported typed request
oma control ask                               # local prompt + GTK confirmation
oma control ask --voice                       # confirm one voice proposal on ask.sock
oma control propose "open Calculator"         # plan only; never executes
oma control get desktop.state
oma control history
oma control stop                              # revoke grants and block dispatch
oma control resume                            # allow newly reviewed plans
```

`status` opens the private journal and reports the emergency stop, login session, registry tool availability, voice system unit and running process flags, controller mode, one-shot broker and Control Core memory setting. It does not dispatch an action, start a service or change policy. `null` means unknown. `unarmed` means no broker socket; a stale socket or denied probe is not proof of approval. Only a successful read-only probe reports `armed`. A running service, enabled feature or installed tool grants no permission. The installed `oma` launcher uses the voice runtime; `python3 control.py` works independently.

The operator CLI follows the `list | map | call` control pattern. `list` shows every live capability and schema. `map [SENSOR ...]` reads versioned system/desktop observations; with no sensors, it shows session, desktop, workspaces, displays and available capabilities. `call CAPABILITY [TARGET] --params JSON` uses the registry schema directly. `call "supported typed request"` accepts only bounded local forms: open or launch an installed app, focus or close one uniquely matched app window, move that window to a workspace, switch workspace, set volume/brightness, or mute/unmute output. Read-only calls return observations; ordinary opens of system-managed apps and fixed OMA web-app launchers execute without a prompt. Other state changes show the exact plan and require interactive confirmation. Non-interactive state changes are refused. `propose` translates the same supported forms into a plan but never executes it. The parser is deterministic and local; it does not accept shell commands or use a model.

## System awareness

```sh
python3 control.py sense
python3 control.py sense hardware.state system.state session.state
python3 control.py sense desktop.state desktop.workspaces desktop.displays --watch
```

`sense` returns a JSON array of observations with source, UTC time, per-subscription version, freshness, sensitivity and authority scope. `null` is unknown. Use `--watch` for one JSON line per change batch: the first is a snapshot. Hyprland events trigger desktop refreshes; all selected sensors refresh every ten seconds. No background daemon or observation archive. Stop with Ctrl+C or `control.py stop`. If login state cannot be verified or the session locks, private sensors return unknown on refresh, not cached values.

Also available: `process.list` (own processes, no arguments), `service.list`, `network.interfaces`, `network.state`, `app.list`, `media.list`. Use `get SENSOR` for a single action receipt instead. Neither route records screen images or microphone input.

## Make a change

```sh
umask 077
plan=$(mktemp)
python3 control.py plan file.create note.txt --params '{"text":"Hello from OMA"}' > "$plan"
python3 control.py review < "$plan"
# Read every target and parameter. Only if you approve, paste the displayed digest:
python3 control.py run --approve PASTE_DIGEST_HERE < "$plan"
python3 control.py get file.read note.txt
```

If the same plan is run twice, the second attempt exits 1 with `already_dispatched`. This does not mean the original action failed. Check `previousStatus`, `history` and the target before making another plan. Exit 2 is for rejection before execution starts.

`plan` produces a request, not an authorization. Plans expire after two minutes. `review` displays the parsed request and computes a SHA-256 fingerprint bound to this state directory and stop generation. **The trusted operator supplies the approval separately.** Never pipe a generated digest straight into `run` or give an untrusted agent this shell, the state directory or the approval argument. A digest is not authentication or a secret. This is a local tool for an operator, not a security boundary against another process running as you.

File creation and moves use Linux `renameat2` without replacement. A crash before publication may leave a hidden `.stage-` file under `files/`; inspect it locally before removing it. A `journal_error` after dispatch means the receipt could not be saved, even if the file exists. Inspect the target before issuing a new request.

`python3 control.py cancel REF` cancels a `cancellationRef`. `stop` blocks new executions and requests interruption of current work. A dispatched operation may already have taken effect: `unknown` means inspect the target before planning again. Closing a window requests a graceful close; an unsaved-work dialog is not success. Use a window address from `desktop.state`. `active` resolves at **plan time** and also requires focus at execution, so a focus change blocks it.

## Let a local client trigger one approved plan

Instead of `run`, the operator can wait for the exact plan on a private Unix socket. Start with a fresh plan and inspect it using `review` as above.

```sh
channel=$(mktemp -d)
python3 control.py serve --socket "$channel/control.sock" --approve PASTE_DIGEST_HERE < "$plan"
```

From another terminal, supply the same plan and socket path to `python3 control.py submit --socket PATH < PLAN`. The client needs neither the approval digest nor access to the journal. The operator process executes its own reviewed copy once, returns the receipt and removes the socket. Changed parameters or reordered steps cannot consume the grant. `stop`, `cancel`, or the earliest deadline revoke it. If the client loses the reply, inspect the operator's receipt and `history` before retrying.

The socket requires a private directory (0700) and a same-user peer. This limits the interface, not the privileges of arbitrary code running as your user. Do not give untrusted clients your shell or unrestricted filesystem access.

## Voice and memory

Both bridges are opt-in. `arm` does **not** start voice. For example, prepare a workspace query in the operator terminal:

```sh
umask 077
plan=$(mktemp)
python3 control.py plan desktop.state > "$plan"
python3 control.py review < "$plan"
OMA_CONTROL_MEMORY=1 python3 control.py arm --approve PASTE_DIGEST_HERE < "$plan"
```

When the separate voice layer is used with `OMA_VOICE_CONTROL=1`, its `os_control` tool can request that exact capability, target and parameters once via `$XDG_RUNTIME_DIR/oma-control/voice.sock`. A window planned as `active` stays pinned to the original identity. An interruption closes the connection and requests cancellation; a dispatched effect may still occur. The operator gets the full receipt, the voice provider only status, error code and selected booleans or numbers. No voice approval, arbitrary commands or replay. Only arm parameters you are comfortable discussing with the provider.

OMA checks the armed capability name at connection and on speech turns. That read-only check never consumes approval or reveals the target or parameters.

For voice, `OMA_VOICE_PROPOSALS=1` exposes `os_propose` and `oma control ask --voice --listen` serves it in the graphical session. Ordinary opens of system-installed apps or fixed OMA web-app launchers run without a prompt, after local app-entry, session, policy and new-window checks. Other actions require a separate local confirmation. User-created executable desktop entries, arbitrary command entries and launch-and-move plans still require confirmation. `oma control status` reports the live feature flags and `reviewableCount`. File content creation and editing stay local. Cancellation never reverses an already-dispatched change.

Use `oma control ask` for typed requests. Try `oma control propose "open ChatGPT"`, `oma control propose "raise the volume by 5%"` or `oma control propose "open Firefox on workspace 3"` to inspect a plan without applying it. Relative changes resolve to an absolute percentage before review.

Set `OMA_CONTROL_MEMORY=1` on the executing process to send definite outcomes to Memory Core through `$XDG_RUNTIME_DIR/oma-memory/service.sock`. No raw target, parameters or evidence. The optional `memory` field reports `recorded`, `withheld` or `unavailable` separately from action status. `python3 control.py experience desktop.state` retrieves past outcomes for the current environment; it cannot grant approval. Transcript storage uses the voice layer's separate consent setting. Neither bridge starts Memory Core.

For upgraded setups, `JARVIS_CONTROL_MEMORY=1` still opts in when `OMA_CONTROL_MEMORY` is unset. Set `OMA_CONTROL_MEMORY=0` to override it. `status` requests only Memory Core health when reporting is enabled; otherwise it never contacts Memory Core.

## Control scope · PRD Part IV

Use `plan CAPABILITY TARGET --params JSON` with the review flow above. Default target: `local`. `get` only allows R0 observations. `list | less` exposes the exact target and parameter constraints. Runtime tools are from `/usr/bin`; unavailable integrations never trigger installation.

| Domain | Operations and limits |
|---|---|
| Applications | `app.list`, `app.launch firefox.desktop --params '{"class":"firefox"}'`. User (`$XDG_DATA_HOME/applications`) and system (`/usr/share/applications`) entries; GIO launch must produce a new matching Hyprland window. Already-open tabs do not count. |
| Inventory | `python3 control.py sense device.state skills.state` reports USB IDs, input classes, Bluetooth link counts and control operations grouped by installed dependencies. No key events or radio scans. Availability is not permission or proof a service is running. |
| Window modes | `window.fullscreen active --params '{"state":"on"}'` or `window.maximize active` with the same parameters. Use `off` to leave that mode. Requires a stable window ID. |
| Desktop | `workspace.switch 2`, `window.focus ADDRESS`, `window.close active`, `window.move ADDRESS --params '{"workspace":2}'`. Float or tile with `window.float ADDRESS --params '{"state":"on"}'` or `off`. For floating windows use `window.position ADDRESS --params '{"x":100,"y":80}'` (absolute logical coordinates) and `window.resize ADDRESS --params '{"width":900,"height":600}'`. Hyprland Lua dispatch; read native IPC first, then hyprctl if needed. |
| Accessibility | `window.controls active` returns eligible roles and references, not labels or text. `window.control_focus active --params '{"index":"REFERENCE"}'` requests focus and checks it, never clicks. Requires an accessible, single-window process, system Python GI and AT-SPI 2. |
| Media | `media.list`, `media.state PLAYER`, `media.set PLAYER --params '{"state":"Paused"}'` (`Playing`, `Paused`, `Stopped`). Only running MPRIS players; no media metadata or player startup. |
| Files | `file.search --params '{"query":"note"}'`, `file.read NAME`, `file.create`, `file.edit` with `text` and current `sha256`, `file.move` or `file.copy NAME --params '{"to":"other"}'`. `file.trash NAME` needs the current `sha256`; `file.trash_list` lists restorable names and `file.restore NAME` brings one back. Private flat workspace only, UTF-8, 65,536 characters per write. Moves, copies and restores never overwrite. |
| Terminal | `terminal.run uname`, `uptime` or `df` with fixed arguments. No interpreter or command strings. |
| Development | `development.run build`, `test` or `debug` runs the named Makefile target in a disposable Bubblewrap overlay of the workspace. No network, host home or retained build outputs. Requires unprivileged namespaces and overlayfs. Checks target exit and trace, not correctness of the build. Use only trusted projects; not a malicious-code sandbox. |
| Browser | `browser.open https://example.org/` in temporary muted headless Chromium. `browser.click` needs `selector` and exact changed HTTPS `destination`; `browser.point` needs `x`, `y`, `destination`. ChromeDriver, one fresh session per action. No personal profile or desktop pointer. Only approve trusted pages; subrequests and redirects are not network-isolated. |
| Services | `service.state UNIT.service`, `service.set UNIT.service --params '{"state":"active"}'` or `inactive`. User systemd only. Inspect unit contents before approval. |
| Packages | `package.state python` queries pacman. `package.install APP.ID.HERE` requires user Flatpak and existing Flathub; no root, system install or automatic dependency setup by this project. |
| Network | `network.state`, `network.wifi --params '{"state":"off"}'` or `on` via NetworkManager. Disabling Wi-Fi can disconnect you. |
| Hardware | `audio.state`, `audio.volume --params '{"percent":35}'`, `audio.mute --params '{"state":"on"}'` via wpctl. `desktop.displays`, `display.brightness --params '{"percent":50}'` via brightnessctl. |
| Workflows | Review a JSON array of 1–32 plans. Ordered execution, single writer, stop on first non-success; no automatic rollback. |
| Unknown applications | `app.inspect NAME.desktop` reports launch metadata, desktop actions and D-Bus support declared by the system entry. Discovery never executes the entry or adds code. |

## Contract and recovery

`plan` emits a v1 ActionRequest (§10.3) with `target: {"id": string}`, `deadlineMs` as Unix milliseconds (maximum five minutes ahead), `authorizationRef: "operator"`, `recoveryPolicy: "inspect"`. Conditions are arrays of `{"field":"workspace","equals":2}` checked against top-level observed state; reads expose available fields. Window plans pin PID and stable ID. `run` consumes up to 256 KiB of JSON and returns an ActionResult (§10.4), or ordered results for an array. Exit 0 means all succeeded, 1 means an action did not succeed, 2 means refusal or invalid input. A command exit alone never proves a desktop change. A postcondition mismatch after mutation is `partial`; interrupted changes and missing confirmation are `unknown`.

State lives in `$XDG_STATE_HOME/oma-control` (default `~/.local/state/oma-control`), files in `files/`. Keep it private. SQLite reserves action ID and idempotency key **before** dispatch, stores status and hashes rather than payloads, and rejects duplicate dispatch even after restart. The journal covers dispatched actions, not refused input. Preserve it when recovering. After a crash inspect `history` and the real target. Create a fresh plan only if the effect is still needed. Stops do not undo completed actions. Do not edit the workspace concurrently outside this tool. An application may launch late, recycle a window address, or require interaction; inspect an uncertain result rather than replaying it.

This layer does not implement speech, memory storage, planning, privileged execution, model access or global input injection. No system settings change at installation. The registry is code-owned, not a dynamic plugin loader.

## Control reference audit

[Freefall 8fc22dd](https://github.com/walidboulanouar/freefall/tree/8fc22dd0255aebf05d1aa777dd2920ebdcdd472a) already contains a Linux client. MIT; reference only, no linked dependency. Scope: inspected control entry points, not a full upstream security or performance audit.

| Source and finding | Linux decision · permission · difficulty | Check / limit |
|---|---|---|
| `clients/linux/src/lib.rs` `run_real`, `require_monitor`: consent gate, stop monitor and core runner | Local approval and stop generation · user · medium | Cancel before and during execution; no global shortcut |
| `clients/linux/src/atspi_dbus.rs`: AT-SPI object access | Scoped role discovery and focus only · explicit · medium | Require focused window, process identity and control readback |
| `clients/linux/src/lib.rs` Linux backends: ScreenCast, PipeWire and RemoteDesktop portal paths | No desktop capture or injection · portal grant would be required · high | Page-relative clicks stay inside an isolated browser; portal support not tested |
| `app/Sources/FreefallCore/ControlPermission.swift`: macOS control permission selection | Linux login session check and unprivileged native interfaces · user · medium | Refuse locked or inactive sessions; no macOS APIs reused |

Run `python3 -m unittest discover -s tests -t . -v`. The tests use temporary files, real Unix sockets and simulated desktop effects; they do not manipulate live windows. `100x verify run` reruns the sampled property checks when the 100x CLI is installed.
