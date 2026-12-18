"""Exercise real PipeWire on an isolated, temporary virtual speaker/mic pair."""
import asyncio
import json
import uuid

import numpy as np

from omarchy_voice.audio import Audio
from omarchy_voice.metrics import Metrics
from omarchy_voice.playback import pipewire, stop_process
from omarchy_voice.speech import Speech


async def probe():
    name = 'probe_' + uuid.uuid4().hex
    # Separate groups: WirePlumber rejects feeding a sink back into its own source.
    sink, mic = name + '_out_sink', name + '_in_mic'
    pairs = []
    metrics = Metrics()
    try:
        for side in ('in', 'out'):
            node = name + '_' + side
            pairs.append(await pipewire(
                'pw-loopback', '-n', node, '-c', '2',
                '-i', f'media.class=Audio/Sink node.name={node}_sink priority.session=0',
                '-o', f'media.class=Audio/Source node.name={node}_mic priority.session=0'))
        await asyncio.sleep(.3)
        async with Audio(mic, sink, metrics) as audio:
            speech = Speech(audio.player.reference)
            pcm = (np.sin(np.arange(12000) * .07) * 1500).astype('<i2').tobytes()
            frames = audio.frames()
            for _ in range(20):
                audio.player.enqueue(pcm)
                for _ in range(6):
                    frame = speech.process(await anext(frames))
                    assert len(frame.pcm) == 640
                audio.player.cancel_pending()
                assert not audio.player.busy
            audio.player.enqueue(pcm[:9600])
            audio.player.finish_reply()
            while audio.player.busy:
                await anext(frames)
        assert len(metrics.samples['stop_ms']) == 20
        print(json.dumps(metrics.report()))
    finally:
        for pair in pairs:
            await stop_process(pair)


if __name__ == '__main__':
    asyncio.run(asyncio.wait_for(probe(), 12))
