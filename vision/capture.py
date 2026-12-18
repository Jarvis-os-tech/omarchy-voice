"""Unified, fail-closed Wayland screen capture, OCR, and selection awareness."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
import uuid

MAX_TEXT = 6000
MAX_SELECTION = 4096
_REDACT = re.compile(
    r'(?i)(?:nvapi-[\w-]+|AIza[0-9A-Za-z_-]{20,}|sk-[0-9A-Za-z_-]{16,}|ghp_[0-9A-Za-z]{20,}'
    r'|(?:api[_-]?key|token|secret|password)\s*[:=]\s*\S+)'
)


class VisionError(RuntimeError):
    def __init__(self, code: str, detail: str = ''):
        super().__init__(detail or code)
        self.code = code


def redact(text: str) -> str:
    return _REDACT.sub('[REDACTED]', text)


def vision_dir() -> Path:
    runtime = os.environ.get('XDG_RUNTIME_DIR')
    if not runtime or not os.path.isabs(runtime):
        raise VisionError('runtime_unavailable', 'XDG_RUNTIME_DIR is unset or relative')
    base = Path(runtime)
    try:
        info = base.lstat()
    except OSError as exc:
        raise VisionError('runtime_unavailable', str(exc)) from exc
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise VisionError('unsafe_runtime_dir', 'Runtime directory permissions must be 0700 owned by user')
    target = base / 'oma-vision'
    target.mkdir(mode=0o700, exist_ok=True)
    tinfo = target.lstat()
    if not stat.S_ISDIR(tinfo.st_mode) or tinfo.st_uid != os.getuid() or tinfo.st_mode & 0o077:
        raise VisionError('unsafe_vision_dir', 'Vision directory must be 0700 owned by user')
    return target


def _run(argv: list[str], *, input_bytes: bytes | None = None, timeout: float = 4.0) -> bytes:
    binary = shutil.which(argv[0])
    if not binary:
        raise VisionError('missing_tool', argv[0])
    try:
        proc = subprocess.run(
            [binary, *argv[1:]],
            input=input_bytes,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise VisionError('tool_failed', str(exc)) from exc
    if proc.returncode != 0:
        raise VisionError('tool_failed', proc.stderr.decode('utf-8', 'replace').strip()[:200])
    return proc.stdout


def _session_locked() -> bool:
    shell_bin = shutil.which('omarchy-shell')
    if shell_bin:
        try:
            proc = subprocess.run([shell_bin, 'lock', 'isLocked'], capture_output=True, text=True, timeout=1.5, check=False)
            if proc.returncode == 0 and proc.stdout.strip().lower() in ('true', '1', 'yes', 'locked'):
                return True
        except (OSError, subprocess.TimeoutExpired):
            return True
    try:
        sid = subprocess.run(['loginctl', 'show-user', str(os.getuid()), '-p', 'Display', '--value'],
                             capture_output=True, text=True, timeout=1.5, check=False).stdout.strip()
        if sid:
            locked = subprocess.run(['loginctl', 'show-session', sid, '-p', 'LockedHint', '--value'],
                                    capture_output=True, text=True, timeout=1.5, check=False).stdout.strip()
            if locked == 'yes':
                return True
    except (OSError, subprocess.TimeoutExpired):
        return True
    return False


def _monitors() -> list[dict]:
    raw = _run(['hyprctl', '-j', 'monitors'], timeout=2.0)
    data = json.loads(raw.decode('utf-8'))
    if not isinstance(data, list):
        raise VisionError('hyprland_unavailable')
    return data


def _active_geometry() -> tuple[str, dict]:
    raw = _run(['hyprctl', '-j', 'activewindow'], timeout=2.0)
    win = json.loads(raw.decode('utf-8'))
    if not isinstance(win, dict) or not win.get('address'):
        raise VisionError('no_active_window')
    at = win.get('at') or [0, 0]
    size = win.get('size') or [0, 0]
    if len(at) != 2 or len(size) != 2 or int(size[0]) <= 0 or int(size[1]) <= 0:
        raise VisionError('invalid_window_geometry')
    geom = f'{int(at[0])},{int(at[1])} {int(size[0])}x{int(size[1])}'
    return geom, {
        'address': win.get('address', ''),
        'class': win.get('class', ''),
        'pid': win.get('pid'),
        'x': int(at[0]),
        'y': int(at[1]),
        'width': int(size[0]),
        'height': int(size[1]),
    }


def screen_available() -> dict:
    if _session_locked():
        raise VisionError('screen_locked', 'Screen capture blocked while session is locked')
    mons = _monitors()
    awake = [m for m in mons if m.get('dpmsStatus', True)]
    if not awake:
        raise VisionError('display_asleep', 'All monitors are DPMS off')
    focused = next((m for m in awake if m.get('focused')), awake[0])
    scale = float(focused.get('scale') or 1.0)
    if scale <= 0:
        scale = 1.0
    return {
        'monitor': focused.get('name', ''),
        'scale': scale,
        'width': int(round(int(focused.get('width', 0)) / scale)),
        'height': int(round(int(focused.get('height', 0)) / scale)),
    }


def capture_screen(region: str = 'active', fmt: str = 'jpeg', *, quality: int = 75) -> dict:
    info = screen_available()
    if fmt not in ('jpeg', 'png'):
        raise VisionError('invalid_format')
    if region not in ('active', 'full'):
        raise VisionError('invalid_region')

    argv = ['grim', '-t', fmt]
    if fmt == 'jpeg':
        argv.extend(['-q', str(max(10, min(95, int(quality))))])
    window_meta = None
    if region == 'active':
        geom, window_meta = _active_geometry()
        argv.extend(['-g', geom])
    argv.append('-')
    img = _run(argv, timeout=5.0)
    if not img:
        raise VisionError('empty_capture')

    vdir = vision_dir()
    ext = 'jpg' if fmt == 'jpeg' else 'png'
    out_path = vdir / f'latest.{ext}'
    fd, tmp_name = tempfile.mkstemp(prefix='.cap-', suffix=f'.{ext}', dir=vdir)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'wb') as f:
            f.write(img)
        os.replace(tmp_name, out_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise

    return {
        'path': str(out_path),
        'bytes': len(img),
        'format': fmt,
        'region': region,
        'display': info,
        'window': window_meta,
    }


def ocr_screen(region: str = 'active') -> dict:
    info = screen_available()
    argv = ['grim', '-t', 'png']
    window_meta = None
    if region == 'active':
        geom, window_meta = _active_geometry()
        argv.extend(['-g', geom])
    argv.append('-')
    png = _run(argv, timeout=5.0)
    langs = os.environ.get('OMARCHY_OCR_LANGS', 'eng')
    if not re.fullmatch(r'[A-Za-z0-9_+]+', langs):
        langs = 'eng'
    out = _run(
        ['tesseract', 'stdin', 'stdout', '--oem', '1', '--psm', '3', '-l', langs, '--dpi', '300',
         '-c', 'preserve_interword_spaces=1'],
        input_bytes=png,
        timeout=8.0,
    )
    text = redact(out.decode('utf-8', 'replace').strip())[:MAX_TEXT]
    return {'text': text, 'region': region, 'display': info, 'window': window_meta}


def _wl_paste(args: list[str]) -> str:
    binary = shutil.which('wl-paste')
    if not binary:
        raise VisionError('missing_tool', 'wl-paste')
    try:
        proc = subprocess.run([binary, *args], capture_output=True, timeout=1.5, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise VisionError('selection_timeout', str(exc)) from exc
    if proc.returncode != 0:
        return ''
    return proc.stdout.decode('utf-8', 'replace')


def read_selection() -> dict:
    if _session_locked():
        raise VisionError('screen_locked', 'Selection access blocked while session is locked')

    primary_types = _wl_paste(['--primary', '--list-types']).splitlines()
    primary_text = ''
    if any(t.startswith('text/plain') or t == 'UTF8_STRING' for t in primary_types):
        primary_text = redact(_wl_paste(['--primary', '--no-newline', '--type', 'text/plain']).strip())[:MAX_SELECTION]

    clip_types = _wl_paste(['--list-types']).splitlines()
    files: list[str] = []
    clip_text = ''
    if 'text/uri-list' in clip_types or 'x-special/gnome-copied-files' in clip_types:
        mime = 'text/uri-list' if 'text/uri-list' in clip_types else 'x-special/gnome-copied-files'
        raw_uris = _wl_paste(['--no-newline', '--type', mime])
        for line in raw_uris.splitlines():
            line = line.strip()
            if not line or line.startswith('#') or line in ('copy', 'cut'):
                continue
            if line.startswith('file://'):
                files.append(line.removeprefix('file://'))
    if not files and any(t.startswith('text/plain') or t == 'UTF8_STRING' for t in clip_types):
        clip_text = redact(_wl_paste(['--no-newline', '--type', 'text/plain']).strip())[:MAX_SELECTION]

    win = None
    try:
        _, win = _active_geometry()
    except VisionError:
        pass

    return {
        'id': uuid.uuid4().hex[:12],
        'primary': primary_text,
        'clipboard': clip_text,
        'files': files[:50],
        'window': win,
    }


def main(argv: list[str] | None = None) -> int:
    import sys
    args = list(sys.argv[1:] if argv is None else argv)
    cmd = args[0] if args else 'inspect'
    region = args[1] if len(args) > 1 else 'active'
    try:
        if cmd == 'selection':
            res = read_selection()
        elif cmd == 'ocr':
            res = ocr_screen(region)
        elif cmd == 'capture':
            res = capture_screen(region)
        elif cmd == 'inspect':
            cap = capture_screen(region)
            ocr = ocr_screen(region)
            sel = read_selection()
            res = {**cap, 'ocr': ocr['text'], 'selection': sel}
        else:
            raise VisionError('unknown_command', cmd)
        print(json.dumps({'ok': True, 'result': res}, ensure_ascii=False))
        return 0
    except VisionError as exc:
        print(json.dumps({'ok': False, 'errorCode': exc.code, 'error': str(exc)}, ensure_ascii=False))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
