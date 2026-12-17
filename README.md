# JARVIS · Linux control

```sh
python3 control.py
```

See the current Hyprland workspace, focused window (`>`) and window addresses. No titles, screenshots or input capture. Run as your desktop user, not root. Requires Linux and Python 3.11+. No pip dependencies, daemon, account or model.

```sh
python3 control.py list                          # human catalog; pipe for v1 JSON manifests
python3 control.py get desktop.state             # machine-readable result
python3 control.py get audio.state
python3 control.py get app.inspect chromium.desktop
python3 control.py history
python3 control.py stop                          # suspend dispatch; revoke all prior approvals
python3 control.py resume                        # new approvals only
```

## Make a change

```sh
umask 077
plan=$(mktemp)
python3 control.py plan file.create note.txt --params '{"text":"Hello from JARVIS"}' > "$plan"
python3 control.py review < "$plan"
# Read every target and parameter. Only if you approve, paste the displayed digest:
python3 control.py run --approve PASTE_DIGEST_HERE < "$plan"
python3 control.py get file.read note.txt
```

If the same plan is run twice, the second attempt exits 1 with `already_dispatched`. This does not mean the original action failed. Check `previousStatus`, `history` and the target before making another plan. Exit 2 is for rejection before execution starts.

`plan` produces a request, not an authorization. Plans expire after two minutes. `review` displays the parsed request and computes a SHA-256 fingerprint bound to this state directory and stop generation. **The trusted operator supplies the approval separately.** Never pipe a generated digest straight into `run` or give an untrusted agent this shell, the state directory or the approval argument. A digest is not authentication or a secret. This is a local tool for an operator, not a security boundary against another process running as you.

File creation and moves use Linux `renameat2` without replacement. A crash before publication may leave a hidden `.stage-` file under `files/`; inspect it locally before removing it. A `journal_error` after dispatch means the receipt could not be saved, even if the file exists. Inspect the target before issuing a new request.

`python3 control.py cancel REF` cancels a `cancellationRef`. `stop` blocks new executions and requests interruption of current work. A dispatched operation may already have taken effect: `unknown` means inspect the target before planning again. Closing a window requests a graceful close; an unsaved-work dialog is not success. Use a window address from `desktop.state`. `active` resolves at **plan time** and also requires focus at execution, so a focus change blocks it.

## Control scope · PRD Part IV

Use `plan CAPABILITY TARGET --params JSON` with the review flow above. Default target: `local`. `get` only allows R0 observations. `list | less` exposes the exact target and parameter constraints. Runtime tools are from `/usr/bin`; unavailable integrations never trigger installation.

| Domain | Operations and limits |
|---|---|
| Applications | `app.list`, `app.launch firefox.desktop --params '{"class":"firefox"}'`. System entries only; GIO launch must produce a new matching Hyprland window. Already-open tabs do not count. |
| Desktop | `workspace.switch 2`, `window.focus ADDRESS`, `window.close active`, `window.move ADDRESS --params '{"workspace":2}'`, `window.resize ADDRESS --params '{"width":900,"height":600}'` for floating windows. Hyprland Lua dispatch; read native IPC first, then hyprctl if needed. |
| Files | `file.search --params '{"query":"note"}'`, `file.read NAME`, `file.create`, `file.edit` with `text` and current `sha256`, `file.move NAME --params '{"to":"other"}'`. Private flat workspace only, UTF-8, 65,536 characters per write. No delete or overwrite on move. |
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

State lives in `$XDG_STATE_HOME/jarvis-control` (default `~/.local/state/jarvis-control`), files in `files/`. Keep it private. SQLite reserves action ID and idempotency key **before** dispatch, stores status and hashes rather than payloads, and rejects duplicate dispatch even after restart. The journal covers dispatched actions, not refused input. Preserve it when recovering. After a crash inspect `history` and the real target. Create a fresh plan only if the effect is still needed. Stops do not undo completed actions. Do not edit the workspace concurrently outside this tool. An application may launch late, recycle a window address, or require interaction; inspect an uncertain result rather than replaying it.

This layer does not implement voice, memory, planning, a privileged broker, model access, global input injection or continuous perception. No system settings are changed at installation. Linux adapters live in `linux.py` and `browser.py`; `control.py` owns validation, policy and journaling. The registry is code-owned, not a dynamic plugin loader. Python was chosen for standard SQLite, subprocess and JSON support without a build step.

## Control reference audit

[Freefall 8fc22dd](https://github.com/walidboulanouar/freefall/tree/8fc22dd0255aebf05d1aa777dd2920ebdcdd472a) already contains a Linux client. MIT; reference only, no linked dependency. Scope: inspected control entry points, not a full upstream security or performance audit.

| Source and finding | Linux decision · permission · difficulty | Check / limit |
|---|---|---|
| `clients/linux/src/lib.rs` `run_real`, `require_monitor`: consent gate, stop monitor and core runner | Local approval and stop generation · user · medium | Cancel before and during execution; no global shortcut |
| `clients/linux/src/atspi_dbus.rs` `DbusSource`: zbus and AT-SPI object access | Browser-scoped WebDriver selectors instead of session-wide accessibility · explicit · medium | Unique selector and changed URL; no general AT-SPI tree access |
| `clients/linux/src/lib.rs` Linux backends: ScreenCast, PipeWire and RemoteDesktop portal paths | No desktop capture or injection · portal grant would be required · high | Page-relative clicks stay inside an isolated browser; portal support not tested |
| `app/Sources/FreefallCore/ControlPermission.swift`: macOS control permission selection | Linux login session check and unprivileged native interfaces · user · medium | Refuse locked or inactive sessions; no macOS APIs reused |

Run `python3 -m unittest -v test_control`. Tests use temporary state and simulated desktop effects; they do not manipulate live windows. `100x verify run` reruns the sampled property checks when the 100x CLI is installed.
