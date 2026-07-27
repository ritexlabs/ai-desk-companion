from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod

import httpx

# ── Shared rate-control for all TTS providers ─────────────────────────────────
# Serialises API calls so we never burst more than one request at a time.
# Initialised lazily so it always binds to the running event loop.
_tts_sem: asyncio.Semaphore | None = None


def _sem() -> asyncio.Semaphore:
    global _tts_sem
    if _tts_sem is None:
        _tts_sem = asyncio.Semaphore(1)
    return _tts_sem


# Simple FIFO cache: (voice, model, speed, text) → MP3 bytes
_tts_cache: dict[tuple, bytes] = {}
_TTS_CACHE_MAX = 256


class TTSProvider(ABC):
    """Synthesise text → audio bytes (MP3). Return None to fall back to browser TTS."""

    @abstractmethod
    async def synthesize(self, text: str) -> bytes | None: ...

    @property
    @abstractmethod
    def format(self) -> str: ...

    @property
    def available(self) -> bool:
        return True


class BrowserTTSProvider(TTSProvider):
    """Sentinel — frontend uses its own Speech Synthesis API."""

    async def synthesize(self, text: str) -> bytes | None:
        return None

    @property
    def format(self) -> str:
        return 'browser'

    @property
    def available(self) -> bool:
        return False


class OpenAITTSProvider(TTSProvider):
    """OpenAI /v1/audio/speech — returns MP3."""

    VOICES  = ('alloy', 'echo', 'fable', 'onyx', 'nova', 'shimmer')
    MODELS  = ('tts-1', 'tts-1-hd')

    def __init__(self, api_key: str, voice: str = 'nova', model: str = 'tts-1', speed: float = 1.05) -> None:
        self._api_key = api_key
        self._voice   = voice if voice in self.VOICES else 'nova'
        self._model   = model if model in self.MODELS else 'tts-1'
        self._speed   = round(max(0.25, min(4.0, speed)), 2)

    @property
    def format(self) -> str:
        return 'mp3'

    async def synthesize(self, text: str) -> bytes | None:
        cache_key = (self._voice, self._model, self._speed, text)

        # Fast path: serve from cache without touching the semaphore
        if cache_key in _tts_cache:
            return _tts_cache[cache_key]

        # Serialise all API calls — never fire more than one at a time
        async with _sem():
            # Another task may have populated the cache while we waited
            if cache_key in _tts_cache:
                return _tts_cache[cache_key]

            audio = await self._call_api(text)
            if audio is not None:
                if len(_tts_cache) >= _TTS_CACHE_MAX:
                    _tts_cache.pop(next(iter(_tts_cache)))
                _tts_cache[cache_key] = audio
            return audio

    async def _call_api(self, text: str) -> bytes | None:
        headers = {'Authorization': f'Bearer {self._api_key}'}
        body = {
            'model':           self._model,
            'voice':           self._voice,
            'input':           text,
            'response_format': 'mp3',
            'speed':           self._speed,
        }
        try:
            async with httpx.AsyncClient(timeout=20.0) as client:
                r = await client.post(
                    'https://api.openai.com/v1/audio/speech',
                    headers=headers,
                    json=body,
                )
                if r.status_code == 429:
                    # Rate-limited: back off and retry once
                    await asyncio.sleep(2.0)
                    r = await client.post(
                        'https://api.openai.com/v1/audio/speech',
                        headers=headers,
                        json=body,
                    )
                return r.content if r.status_code == 200 else None
        except Exception:
            return None


class ElevenLabsTTSProvider(TTSProvider):
    """ElevenLabs streaming TTS — returns MP3."""

    def __init__(self, api_key: str, voice_id: str = 'Rachel') -> None:
        self._api_key  = api_key
        self._voice_id = voice_id

    @property
    def format(self) -> str:
        return 'mp3'

    async def synthesize(self, text: str) -> bytes | None:
        try:
            async with httpx.AsyncClient(timeout=20.0) as client:
                r = await client.post(
                    f'https://api.elevenlabs.io/v1/text-to-speech/{self._voice_id}',
                    headers={
                        'xi-api-key':    self._api_key,
                        'Content-Type':  'application/json',
                    },
                    json={
                        'text':     text,
                        'model_id': 'eleven_monolingual_v1',
                        'voice_settings': {'stability': 0.50, 'similarity_boost': 0.75},
                    },
                )
                return r.content if r.status_code == 200 else None
        except Exception:
            return None
