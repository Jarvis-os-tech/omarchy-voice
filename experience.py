"""Best-effort control observations. Recalled methods are data, never grants."""
import hashlib
import json
import os
from pathlib import Path

import broker
from linux import CAPABILITIES, ActionError, require


def _call(message):
    runtime = os.environ.get('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}'
    path = Path(runtime) / 'oma-memory/service.sock'
    try:
        with broker.connection(path, 0.25) as peer:
            peer.sendall(json.dumps(message).encode() + b'\n')
            wire = broker._receive(peer, 65536, 0.25)
        reply = json.loads(wire)
        if wire.endswith(b'\n') and isinstance(reply, dict) and reply.get('ok') is True:
            return reply['result']
    except (ActionError, OSError, KeyError, ValueError, RecursionError):
        pass
    raise ActionError('memory_unavailable')


def _environment():
    if os.environ.get('HYPRLAND_INSTANCE_SIGNATURE'):
        return 'linux:control-v1:hyprland'
    return 'linux:control-v1:wayland' if os.environ.get('WAYLAND_DISPLAY') else 'linux:control-v1:other'


def _digest(value):
    data = json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


def record(request, result):
    """Report a single completed step without changing or replacing its receipt."""
    try:
        capability = request['capabilityId']
        spec = CAPABILITIES.get(capability)
        outcome = {'succeeded': 'success', 'failed': 'failure'}.get(result['status'])
        if not spec or not outcome or request['actionId'] != result['actionId']:
            return 'withheld'
        evidence = result['evidence']
        if outcome == 'success' and not evidence:
            return 'withheld'
        event = dict(source_type='tool', tool=capability, environment=_environment(),
                     action='linux:' + capability, outcome=outcome,
                     event_id='control_' + _digest([capability, request['idempotencyKey'], outcome]),
                     text=f'Control {capability}: {outcome}. Verification strategy: {spec.source}.',
                     result='sha256:' + _digest(evidence) if evidence else 'No observation')
        receipt = _call({'op': 'record', 'event': event})
        if receipt['operation'] in ('ADD', 'MERGE', 'NO_CHANGE') and receipt.get('memory_id'):
            return 'recorded'
        return 'withheld'
    except (ActionError, OSError, KeyError, TypeError, ValueError, RecursionError, OverflowError):
        return 'unavailable'


def recall(capability):
    """Return the memory service's ranking, not an execution plan."""
    require(isinstance(capability, str) and capability in CAPABILITIES, 'unknown_capability')
    rows = _call({'op': 'experience', 'tool': capability, 'environment': _environment()})
    require(isinstance(rows, list) and all(isinstance(row, dict) and row.keys() ==
            {'method', 'success', 'failure', 'confidence', 'evidence'} for row in rows), 'memory_unavailable')
    return rows
