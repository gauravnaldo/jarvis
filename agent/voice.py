"""voice.py — ElevenLabs speech in and out, server-side only.

The API key never reaches the browser. /api/speak returns mp3 bytes,
/api/listen returns a transcript. Both use urllib (stdlib); multipart is
built by hand.

Defaults:
  ELEVENLABS_VOICE_ID  Rachel (21m00Tcm4TlvDq8ikWAM)
  ELEVENLABS_MODEL     eleven_turbo_v2_5 (fast; ~160k chars/mo free tier)
  ELEVENLABS_STT_MODEL scribe_v1
"""

import json
import os
import re
import urllib.parse
import urllib.request
import uuid

API = "https://api.elevenlabs.io"
# Community "Jarvis" clone from the Voice Library (wDsJlOXPqcvIUKdLXjDs).
# Closest Bettany register available; needs the paid Creator tier —
# free accounts get a 400/402 from it, and voice.py falls back to George.
# Set ELEVENLABS_VOICE_ID to your own instant clone for a closer match.
DEFAULT_VOICE = "wDsJlOXPqcvIUKdLXjDs"
FALLBACK_VOICE = "JBFqnCBsd6RMkjVDRZzb"  # George


class VoiceError(Exception):
    pass


class Voice:
    def __init__(self, api_key, voice_id=DEFAULT_VOICE, tts_model="eleven_turbo_v2_5", stt_model="scribe_v1"):
        self.api_key = api_key
        self.voice_id = voice_id or DEFAULT_VOICE
        self.tts_model = tts_model
        self.stt_model = stt_model
        self.available = bool(api_key)

    # ------------------------------------------------------------ speech out
    def tts(self, text):
        """Return mp3 bytes for text. Raises VoiceError on failure."""
        if not self.available:
            raise VoiceError("ELEVENLABS_API_KEY not set — add it to .env")
        try:
            return self._tts_with(self.voice_id, text)
        except VoiceError as e:
            if self.voice_id != FALLBACK_VOICE and ("402" in str(e) or "400" in str(e)):
                self.voice_id = FALLBACK_VOICE
                return self._tts_with(self.voice_id, text)
            raise

    def _tts_with(self, voice_id, text):
        url = f"{API}/v1/text-to-speech/{voice_id}"
        body = json.dumps({
            "text": text,
            "model_id": self.tts_model,
            # measured, dry, consistent delivery — Bettany-like, not chirpy
            "voice_settings": {"stability": 0.5, "similarity_boost": 0.85, "style": 0.3},
        }).encode()
        req = urllib.request.Request(
            url, data=body, method="POST",
            headers={
                "xi-api-key": self.api_key,
                "Content-Type": "application/json",
                "Accept": "audio/mpeg",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            detail = e.read()[:300].decode("utf-8", "ignore")
            if e.code == 402 and "library voices" in detail:
                raise VoiceError(
                    "This voice needs a paid plan. Add your own voice to .env: "
                    "ELEVENLABS_VOICE_ID=<voice_id> (e.g. an instant voice clone)"
                ) from e
            raise VoiceError(f"ElevenLabs TTS HTTP {e.code}: {detail}") from e
        except Exception as e:
            raise VoiceError(f"ElevenLabs TTS network error: {e}") from e

    # ------------------------------------------------------------ speech in
    def stt(self, audio_bytes, mime="audio/webm"):
        """Transcribe audio via ElevenLabs Scribe. Returns transcript text."""
        if not self.available:
            raise VoiceError("ELEVENLABS_API_KEY not set — add it to .env")
        boundary = "----jarvis" + uuid.uuid4().hex
        parts = []
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"model_id\"\r\n\r\n{self.stt_model}\r\n")
        ext = "webm" if "webm" in mime else "m4a"
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"turn.{ext}\"\r\n"
            f"Content-Type: {mime}\r\n\r\n"
        )
        body = b"".join(p.encode("utf-8") for p in parts) + audio_bytes + f"\r\n--{boundary}--\r\n".encode()
        req = urllib.request.Request(
            f"{API}/v1/speech-to-text", data=body, method="POST",
            headers={
                "xi-api-key": self.api_key,
                "Content-Type": f"multipart/form-data; boundary={boundary}",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                data = json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            raise VoiceError(f"ElevenLabs STT HTTP {e.code}: {e.read()[:200].decode('utf-8', 'ignore')}") from e
        except Exception as e:
            raise VoiceError(f"ElevenLabs STT network error: {e}") from e
        text = (data.get("text") or "").strip()
        return re.sub(r"\s+", " ", text)

    # -------------------------------------------------------- instant clone
    def clone_voice(self, name, audio_bytes):
        """Instant Voice Clone: create a new voice from one audio clip.

        Free tier: 2 clones. Returns (voice_id, name). The clip should be
        1-3 minutes of clean, single-speaker speech; mp3/m4a/wav all work.
        """
        if not self.available:
            raise VoiceError("ELEVENLABS_API_KEY not set — add it to .env")
        boundary = "----jarvisclone" + uuid.uuid4().hex
        body = (
            b"".join(
                [
                    f"--{boundary}\r\nContent-Disposition: form-data; name=\"name\"\r\n\r\n{name}\r\n".encode("utf-8"),
                    f"--{boundary}\r\nContent-Disposition: form-data; name=\"files\"; filename=\"clone.mp3\"\r\nContent-Type: audio/mpeg\r\n\r\n".encode("utf-8"),
                ]
            )
            + audio_bytes
            + f"\r\n--{boundary}--\r\n".encode()
        )
        req = urllib.request.Request(
            f"{API}/v1/voices/add?name={urllib.parse.quote(name)}",
            data=body, method="POST",
            headers={
                "xi-api-key": self.api_key,
                "Content-Type": f"multipart/form-data; boundary={boundary}",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                data = json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            raise VoiceError(f"ElevenLabs clone HTTP {e.code}: {e.read()[:200].decode('utf-8', 'ignore')}") from e
        except Exception as e:
            raise VoiceError(f"ElevenLabs clone network error: {e}") from e
        vid = data.get("voice_id")
        if not vid:
            raise VoiceError("Cloning failed — ElevenLabs returned no voice id.")
        return vid, data.get("name") or name
