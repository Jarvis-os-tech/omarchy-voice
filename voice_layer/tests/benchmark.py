"""Run from the project root with PYTHONPATH=. No hardware microphone is opened."""
import argparse
import asyncio
import json
from time import monotonic

from omarchy_voice.__main__ import credentials
from omarchy_voice.coordinator import Coordinator
from omarchy_voice.metrics import Metrics
from omarchy_voice.playback import Playback
from omarchy_voice.providers import MODEL, live_config
from omarchy_voice.speech import Frame, Speech


def local():
    metrics = Metrics()
    player = Playback('unused', metrics)
    speech = Speech(player.reference)
    core = Coordinator(player, metrics)
    samples = b'\x31\x02\x11\xf2' * 160
    for _ in range(200):
        start = monotonic()
        speech.process(samples)
        metrics.observe('preprocess_ms', (monotonic() - start) * 1000)
        core.audio(bytes(960 * 50))
        core.cancel_audio()
        assert not player.busy
        core.generating = core.fenced = False
    quiet = Frame(bytes(640), False, 0)
    voice = Frame(samples, True, .05)
    for i in range(10000):
        core.frame(voice, i * 2)
        core.frame(quiet, i * 2 + .8)
    assert core.turn == 10000 and len(metrics.samples['endpoint_ms']) <= 2048
    metrics.samples.pop('endpoint_ms')  # simulated clock; not a latency measurement
    return metrics.report()


async def live(count, env_file):
    from google import genai
    metrics = Metrics()
    keys, _ = credentials(env_file)
    if not keys:
        raise SystemExit('GEMINI_API_KEY is required')
    async with genai.Client(api_key=keys[0], http_options={'api_version': 'v1beta'}).aio as client:
        async with client.live.connect(model=MODEL, config=live_config('Aoede', None, True)) as session:
            if not session.setup_complete:
                raise RuntimeError('Setup rejected')
            for index in range(count):
                start = monotonic()
                await session.send_realtime_input(text=f'Say only the number {index + 1} in English.')
                first = None
                async for msg in session.receive():
                    content = msg.server_content
                    if content and content.model_turn:
                        for part in content.model_turn.parts or ():
                            if part.inline_data and part.inline_data.data:
                                if first is None:
                                    first = monotonic()
                                    metrics.observe('text_to_audio_ms', (first - start) * 1000)
                                metrics.count('rx_pcm_bytes', len(part.inline_data.data))
                if first is None:
                    raise RuntimeError('No audio response')
    return metrics.report()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live', type=int, choices=range(1, 11), help='Send this many synthetic text questions to Gemini')
    parser.add_argument('--env-file')
    args = parser.parse_args()
    if args.live:
        try:
            report = asyncio.run(asyncio.wait_for(live(args.live, args.env_file), timeout=10 + 8 * args.live))
        except Exception as error:
            raise SystemExit(f'Live probe failed: {type(error).__name__} {getattr(error, "code", "")}') from None
    else:
        report = local()
    print(json.dumps(report))
