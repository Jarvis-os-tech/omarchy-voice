"""Opt-in transcript sink and read-only recall. Never handles audio or credentials."""
import asyncio
from datetime import UTC, datetime
from hashlib import blake2s
import json
import os
from pathlib import Path
import secrets
import socket
import struct


class Memory:
    def __init__(self, metrics):
        self.metrics = metrics
        runtime = Path(os.environ.get('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}')
        self.socket = runtime / 'oma-memory' / 'service.sock'
        self.conversation = 'conv_' + secrets.token_hex(16)
        self.records = asyncio.Queue(maxsize=16)
        self.writer = self.reader = self.call_id = None
        self.reset()

    def reset(self, *, overlap=False):
        self.overlap = overlap
        self.cancel()
        self.text = self.reply = ''
        self.ambiguous = False
        self.label = ''

    def input(self, segment):
        if not segment.text:
            return
        self.cancel()  # A late correction can arrive even after the local endpoint.
        label = segment.speaker_label or ''
        if self.text and label != self.label:
            self.ambiguous = True
        self.label = label
        self.text += segment.text[:4097 - len(self.text)]

    def output(self, text):
        self.reply += text[:4097 - len(self.reply)]

    def complete(self, turn, accepted):
        # An acknowledgment can end before the previous assistant reply does.
        if accepted and not self.overlap:
            self.finish(turn)
        else:
            self.reply = ''
            self.cancel()
        self.overlap = False

    def finish(self, turn, *, include_reply=True):
        text, reply = self.text.strip(), self.reply.strip() if include_reply else ''
        overflow = len(self.text) > 4096 or (include_reply and len(self.reply) > 4096)
        self.text = self.reply = ''
        if self.ambiguous or not (text or reply):
            return
        if overflow or self.records.full():
            self.metrics.count('memory_drops')
            return
        # Provider labels distinguish speakers only within this conversation.
        identity = (self.conversation + self.label).encode(errors='surrogatepass')
        subject = 'voice_' + blake2s(identity, digest_size=16).hexdigest()
        event = {
            'event_id': 'evt_' + secrets.token_hex(16), 'conversation_id': self.conversation,
            'turn_id': str(turn), 'observed_at': datetime.now(UTC).isoformat(),
            'speaker_id': subject if text else 'assistant', 'subject_id': subject,
            'source_type': 'voice' if text else 'assistant', 'text': text or reply,
        }
        if text and reply:
            event['reply'] = reply
        self.records.put_nowait(event)
        if not self.writer or self.writer.done():
            self.writer = asyncio.create_task(self._write())

    async def _write(self):
        while not self.records.empty():
            try:
                await self._request({'op': 'record', 'event': self.records.get_nowait()})
            finally:
                self.records.task_done()

    async def healthy(self):
        status = await self._request({'op': 'status', 'health_only': True})
        return isinstance(status, dict) and status.get('healthy') is True

    async def _request(self, payload):
        timeout = {'status': .5, 'recall': .5}.get(payload['op'], 5.5)
        try:
            async with asyncio.timeout(timeout):
                reader, writer = await asyncio.open_unix_connection(self.socket)
                try:
                    peer = writer.get_extra_info('socket').getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
                    if struct.unpack('iII', peer)[1] != os.getuid():
                        raise PermissionError('Unexpected memory service owner')
                    writer.write(json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode() + b'\n')
                    await writer.drain()
                    line = await reader.readuntil(b'\n')
                finally:
                    writer.close()
                response = json.loads(line)
                if isinstance(response, dict) and response.get('ok') is True:
                    return response.get('result')
        except (TimeoutError, OSError, ValueError, RecursionError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            pass
        self.metrics.count('memory_errors')
        return None

    def start(self, call_id, query, turn, generation):
        if (self.overlap or self.ambiguous or not call_id or call_id == self.call_id or not isinstance(query, str)
                or not query.strip() or len(query) > 4096):
            return
        self.cancel()
        self.call_id = call_id
        self.origin = turn, generation
        self.reader = asyncio.create_task(self._recall(query, turn))

    async def _recall(self, query, turn):
        result = await self._request({
            'op': 'recall', 'query': query, 'conversation_id': self.conversation, 'turn_id': str(turn),
        })
        if not isinstance(result, dict) or not isinstance(result.get('items'), list):
            return {'error': 'Memory unavailable'}
        # Only ranked, non-sensitive text crosses the provider boundary.
        items = []
        for item in result['items']:
            if (isinstance(item, dict) and item.get('sensitivity', 'ordinary') == 'ordinary'
                    and item.get('status', 'active') == 'active' and isinstance(item.get('text'), str)
                    and item['text'].strip()):
                items.append({'text': item['text'][:1024]})
                if len(items) == 3:
                    break
        return {'items': items, 'research_needed': result.get('research_needed') is True}

    def cancel(self):
        if self.reader:
            self.reader.cancel()
            self.reader = self.call_id = None

    def take(self, turn, generation):
        if not self.reader or not self.reader.done():
            return None
        if self.origin != (turn, generation) or self.reader.cancelled():
            self.cancel()
            return None
        call_id = self.call_id
        if self.reader.exception() is not None:
            self.reader = self.call_id = None
            self.metrics.count('memory_errors')
            return call_id, {'error': 'Memory unavailable'}
        result = self.reader.result()
        self.reader = self.call_id = None
        return call_id, result

    async def close(self):
        jobs = [task for task in (self.reader, self.writer) if task]
        self.reset()
        if self.writer:
            self.writer.cancel()
            self.writer = None
        while not self.records.empty():
            self.records.get_nowait()
            self.records.task_done()
        if jobs:
            await asyncio.gather(*jobs, return_exceptions=True)
