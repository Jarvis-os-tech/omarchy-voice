"""Session capabilities and bounded local health checks. Never request an action."""
import asyncio
from contextlib import suppress
from time import monotonic


class Skills:
    def __init__(self, config, memory_state):
        self.names = {f.name for tool in config.tools or () for f in tool.function_declarations or ()}
        self.path = memory_state
        self.previous = None
        with suppress(OSError, UnicodeError):
            value = self.path.read_text()
            if value in ('off', 'connected', 'unavailable'):
                self.previous = value
        self.task = None
        self.current = None
        self.pending = ''

    def start(self, core):
        self.cancel()
        self.task = asyncio.create_task(self.refresh(core))
        core.workers.add(self.task)
        self.task.add_done_callback(core.workers.discard)

    def cancel(self):
        if self.task:
            self.task.cancel()
            self.task = None

    async def refresh(self, core):
        async with asyncio.TaskGroup() as group:
            health = group.create_task(core.memory.healthy()) if 'recall' in self.names else None
            approval = group.create_task(core.desktop.approval()) if 'os_control' in self.names else None
            catalog = group.create_task(core.desktop.catalog()) if 'os_propose' in self.names else None
        memory = 'off'
        if health:
            memory = 'connected' if health.result() else 'unavailable'
        desktop = 'off'
        if approval:
            name = approval.result()
            desktop = f'armed for {name} only' if name else 'unarmed (no approval confirmed)'
        if catalog:
            available = catalog.result()
            status = ('control daemon offline' if available is None else
                      'desktop control stopped' if not available else
                      'desktop control ready; available operations: ' + available)
            desktop = status if (desktop == 'off' or 'os_propose' in self.names) else f'{desktop}; {status}'
        reason = 'off'
        if 'reason' in self.names:
            blocked = core.reason.unauthorized or monotonic() < core.reason.retry_at
            reason = 'unavailable' if blocked else 'configured'
        state = memory, desktop, reason
        if state == self.current:
            return
        self.current = state
        change = ''
        if memory != self.previous:
            if self.previous:
                change = f' (previously {self.previous})'
            self.previous = memory
            with suppress(OSError):
                temp = self.path.with_suffix('.new')
                temp.write_text(memory)
                temp.replace(self.path)
        self.pending = (f'OMA skill update, context only: memory {memory}{change}; '
                        f'desktop control {desktop}; background reasoning {reason}.')

    def take(self):
        text, self.pending = self.pending, ''
        return text
