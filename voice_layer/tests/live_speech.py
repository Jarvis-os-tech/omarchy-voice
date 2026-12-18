"""Request and verify an OMA greeting from Gemini Live without opening a microphone."""
import argparse
import asyncio
import json
import re
from time import monotonic

from google import genai

from omarchy_voice.__main__ import credentials
from omarchy_voice.metrics import Metrics
from omarchy_voice.persona import greeting
from omarchy_voice.providers import MODEL, live_config


async def preview(client, metrics):
    config = live_config('Aoede', None, False)
    config.output_audio_transcription = genai.types.AudioTranscriptionConfig()
    spoken, size = [], 0
    async with client.live.connect(model=MODEL, config=config) as session:
        start = monotonic()
        await session.send_client_content(
            turns={'role': 'user', 'parts': [{'text': greeting()}]}, turn_complete=True)
        async for message in session.receive():
            if message.data:
                size += len(message.data)
                if size > 24000 * 2 * 16:
                    raise RuntimeError('Unexpectedly long introduction')
                if 'first_audio_ms' not in metrics.samples:
                    metrics.observe('first_audio_ms', (monotonic() - start) * 1000)
            content = message.server_content
            if content and content.output_transcription:
                spoken.append(content.output_transcription.text or '')
        text = ''.join(spoken).strip()
        if size < 12000 or not text:
            raise RuntimeError('No complete spoken opening')
        if "i'm oma, your operating system" in text.casefold():
            raise RuntimeError('The opening used a canned static introduction')
        print(text)
        return size


async def probe(key):
    metrics = Metrics()
    async with genai.Client(api_key=key, http_options={'api_version': 'v1beta'}).aio as client:
        metrics.count('intro_pcm_bytes', await preview(client, metrics))
    print(json.dumps(metrics.report()))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--env-file')
    keys, _ = credentials(parser.parse_args().env_file)
    if not keys:
        raise SystemExit('GEMINI_API_KEY required')
    try:
        asyncio.run(asyncio.wait_for(probe(keys[0]), 30))
    except Exception as error:
        raise SystemExit(f'Live introduction failed: {type(error).__name__} {getattr(error, "code", "")}') from None
