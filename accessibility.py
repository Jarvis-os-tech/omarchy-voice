"""Short-lived AT-SPI worker. Never read labels, values or document contents."""
import hashlib
import json
from pathlib import Path
import re
import signal
import sys
import time

import gi

gi.require_version('Atspi', '2.0')
from gi.repository import Atspi, GLib


R, S = Atspi.Role, Atspi.StateType
CONTAINERS = {R.APPLICATION, R.FRAME, R.WINDOW, R.DIALOG, R.ROOT_PANE, R.PANEL,
              R.FILLER, R.GROUPING, R.LAYERED_PANE, R.SPLIT_PANE, R.SCROLL_PANE,
              R.VIEWPORT, R.TOOL_BAR, R.TITLE_BAR, R.MENU_BAR, R.MENU, R.POPUP_MENU,
              R.PAGE_TAB_LIST, R.OPTION_PANE, R.INFO_BAR}
CONTROLS = {R.BUTTON, R.TOGGLE_BUTTON, R.PUSH_BUTTON_MENU, R.CHECK_BOX, R.SWITCH,
            R.RADIO_BUTTON, R.SLIDER, R.PAGE_TAB, R.MENU_ITEM, R.CHECK_MENU_ITEM,
            R.RADIO_MENU_ITEM}


def check_process(pid, ticks):
    # Field 2 (comm) can contain spaces and closing parentheses.
    stat = Path(f'/proc/{pid}/stat').read_bytes().rsplit(b')', 1)[1].split()
    if int(stat[19]) != ticks:
        raise ValueError('process_changed')


def candidates(desktop, pid, ticks):
    remaining = 256

    def walk(node, path, depth):
        nonlocal remaining
        remaining -= 1
        if node is None or node.get_process_id() != pid:
            return
        role = node.get_role()
        if role not in CONTAINERS and role not in CONTROLS:
            return
        if depth == 0:
            if role != R.APPLICATION:
                return
            # Read back state from the application, not the pre-focus cache.
            node.set_cache_mask(Atspi.Cache(0))
        state = node.get_state_set()
        if any(state.contains(flag) for flag in (S.EDITABLE, S.DEFUNCT, S.STALE)):
            return
        if role in (R.FRAME, R.WINDOW, R.DIALOG) and not state.contains(S.ACTIVE):
            return
        if role in CONTROLS:
            if not all(state.contains(flag) for flag in (S.VISIBLE, S.SHOWING, S.FOCUSABLE)):
                return
            component = node.get_component_iface()
            if component is None or not node.app.bus_name or not node.path:
                return
            identity = f'{pid}:{ticks}:{node.app.bus_name}:{node.path}:{role.value_nick}'
            token = hashlib.blake2s(identity.encode(), digest_size=8).hexdigest()
            yield node, component, {'index': f'{path}:{token}', 'role': role.value_nick,
                                    'focused': state.contains(S.FOCUSED)}
        elif depth < 12:
            for i in range(node.get_child_count()):
                if not remaining:
                    return
                yield from walk(node.get_child_at_index(i), f'{path}.{i}', depth + 1)

    for i in range(min(64, desktop.get_child_count())):
        if not remaining:
            return
        yield from walk(desktop.get_child_at_index(i), str(i), 0)


def inspect_controls(desktop, pid, ticks, index=None):
    check_process(pid, ticks)
    controls = []
    for node, component, item in candidates(desktop, pid, ticks):
        if index is None:
            controls.append(item)
            if len(controls) == 32:
                break
        elif item['index'] == index:
            check_process(pid, ticks)
            if not component.grab_focus():
                raise ValueError('focus_refused')
            for _ in range(8):
                if node.get_state_set().contains(S.FOCUSED):
                    if node.get_process_id() != pid:
                        raise ValueError('process_changed')
                    check_process(pid, ticks)
                    return dict(item, focused=True)
                time.sleep(0.03)
            raise ValueError('focus_unconfirmed')
    if not controls:
        raise ValueError('control_unavailable')
    check_process(pid, ticks)
    return {'controls': controls}


def main(args):
    pid, ticks, action, *extra = args
    if not re.fullmatch('[1-9][0-9]{0,6}', pid) or not re.fullmatch('[0-9]{1,20}', ticks):
        raise ValueError('invalid_process')
    if action == 'focus' and len(extra) == 1:
        if not re.fullmatch(r'[0-9]{1,3}(?:\.[0-9]{1,3}){1,12}:[0-9a-f]{16}', extra[0]):
            raise ValueError('invalid_reference')
    elif action != 'list' or extra:
        raise ValueError('invalid_operation')
    Atspi.set_timeout(150, 300)
    if Atspi.init() != 0:
        raise ValueError('accessibility_unavailable')
    return inspect_controls(Atspi.get_desktop(0), int(pid), int(ticks), *extra)


if __name__ == '__main__':
    signal.alarm(3)
    try:
        print(json.dumps(main(sys.argv[1:]), separators=(',', ':')))
    except (GLib.Error, OSError, ValueError, IndexError, AttributeError):
        sys.exit(1)
