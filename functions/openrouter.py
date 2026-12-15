# -*- coding: utf-8 -*-

"""
This module provides functions to list TTS models/voices and convert text to
speech using the OpenRouter Audio Speech API (POST /api/v1/audio/speech).
"""

import io
import os
import re
import shutil
import traceback
import wave
import requests

OPENROUTER_SPEECH_URL = "https://openrouter.ai/api/v1/audio/speech"
OPENROUTER_SPEECH_MODELS_URL = "https://openrouter.ai/api/v1/audio/speech/models"

_CONTENT_TYPE_TO_FORMAT = {
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/wave": "wav",
    "audio/ogg": "ogg",
    "audio/opus": "opus",
    "audio/flac": "flac",
    "audio/aac": "aac",
    "audio/mp4": "mp4",
    "audio/webm": "webm",
}


def _write_pcm_to_wav(pcm_bytes: bytes, output_filename: str, content_type: str) -> None:
    """Wrap raw 16-bit PCM bytes in a WAV header using Content-Type rate/channels."""
    rate_match = re.search(r"rate=(\d+)", content_type)
    channels_match = re.search(r"channels=(\d+)", content_type)
    sample_rate = int(rate_match.group(1)) if rate_match else 24000
    channels = int(channels_match.group(1)) if channels_match else 1

    with wave.open(output_filename, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)


def _export_audio_to_wav(
    audio_bytes: bytes,
    output_filename: str,
    content_type: str = "",
    default_format: str = "mp3",
) -> bool:
    """Convert OpenRouter audio bytes to a playable WAV file."""
    if not audio_bytes:
        print("OpenRouter TTS returned empty audio payload.")
        return False

    if audio_bytes[:4] == b"RIFF":
        with open(output_filename, "wb") as out:
            out.write(audio_bytes)
        return True

    ct_lower = (content_type or "").lower()
    mime_type = ct_lower.split(";")[0].strip()

    if mime_type in ("audio/pcm", "audio/l16"):
        _write_pcm_to_wav(audio_bytes, output_filename, ct_lower)
        return True

    source_format = _CONTENT_TYPE_TO_FORMAT.get(mime_type, default_format)

    try:
        from pydub import AudioSegment

        if not shutil.which("ffmpeg"):
            try:
                import imageio_ffmpeg
                AudioSegment.converter = imageio_ffmpeg.get_ffmpeg_exe()
            except Exception:
                pass

        buf = io.BytesIO(audio_bytes)
        try:
            segment = AudioSegment.from_file(buf, format=source_format)
        except Exception:
            buf.seek(0)
            segment = AudioSegment.from_file(buf)
        segment.export(output_filename, format="wav")
        return True
    except Exception as e:
        print(
            f"Failed to decode OpenRouter audio (content-type={content_type!r}, "
            f"len={len(audio_bytes)}, head={audio_bytes[:16]!r}): {e}"
        )
        traceback.print_exc()
        return False


def _extract_model_voices(model: dict) -> list[str]:
    """Extract enumerated voice names from an OpenRouter speech model entry."""
    voices = []
    seen = set()

    def _collect_from_params(params):
        if not isinstance(params, dict):
            return
        voice_param = params.get("voice")
        values = []
        if isinstance(voice_param, dict):
            raw_values = voice_param.get("enum") or voice_param.get("values")
            if isinstance(raw_values, list):
                values = raw_values
        elif isinstance(voice_param, list):
            values = voice_param

        for item in values:
            v = item.get("id") or item.get("name") if isinstance(item, dict) else item
            if isinstance(v, str) and v and v not in seen:
                seen.add(v)
                voices.append(v)

    for endpoint in model.get("endpoints") or []:
        if not isinstance(endpoint, dict):
            continue
        _collect_from_params(endpoint.get("supported_parameters"))
        for modality in endpoint.get("output_modalities") or []:
            if isinstance(modality, dict):
                _collect_from_params(modality.get("supported_parameters"))

    _collect_from_params(model.get("supported_parameters"))
    return voices


def _fetch_speech_models(api_key: str = None) -> list[dict]:
    """Fetch raw speech model entries from OpenRouter."""
    resolved_key = (api_key or os.environ.get("OPENROUTER_API_KEY") or "").strip()
    headers = {}
    if resolved_key:
        headers["Authorization"] = f"Bearer {resolved_key}"

    response = requests.get(
        OPENROUTER_SPEECH_MODELS_URL,
        headers=headers,
        timeout=20,
    )
    if not response.ok:
        print(f"OpenRouter list models error ({response.status_code}): {response.text}")
        return []
    return response.json().get("data") or []


def openrouter_list_models(api_key: str = None) -> list[dict]:
    """List available TTS models from OpenRouter (`id` and `name`)."""
    try:
        data = _fetch_speech_models(api_key=api_key)
        models = []
        for model in data:
            model_id = model.get("id")
            if not model_id:
                continue
            models.append({
                "id": model_id,
                "name": model.get("name") or model_id,
            })
        return models
    except Exception as e:
        print(f"An error occurred while listing OpenRouter models: {e}")
        traceback.print_exc()
        return []


def openrouter_list_voices(api_key: str = None, model: str = None) -> list[dict]:
    """
    Lists available voices for the selected OpenRouter TTS `model`.
    Falls back to the first available model if `model` is not specified.
    """
    try:
        data = _fetch_speech_models(api_key=api_key)
        if not data:
            return []

        target = None
        if model:
            for item in data:
                if item.get("id") == model:
                    target = item
                    break
        if target is None and not model:
            target = data[0]
        if target is None:
            return []

        return [{"id": v, "name": v} for v in _extract_model_voices(target)]
    except Exception as e:
        print(f"An error occurred while listing OpenRouter voices: {e}")
        traceback.print_exc()
        return []


def openrouter_process_audio(
    text: str,
    output_filename: str,
    voice: str = "alloy",
    lang: str = "en",
    api_key: str = None,
    model: str = None,
) -> bool:
    """
    Synthesizes speech from `text` using OpenRouter's /api/v1/audio/speech endpoint.
    """
    resolved_key = (api_key or os.environ.get("OPENROUTER_API_KEY") or "").strip()
    if not resolved_key:
        print("OpenRouter API key is missing. Set it in Config or OPENROUTER_API_KEY.")
        return False

    try:
        model_id = model
        voice_id = voice
        if not model_id and voice and "::" in voice:
            model_id, voice_id = voice.split("::", 1)
        if not model_id:
            print("OpenRouter TTS model is missing. Select a model in Config.")
            return False

        headers = {
            "Authorization": f"Bearer {resolved_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": model_id,
            "input": text,
            "response_format": "mp3",
        }
        if voice_id:
            payload["voice"] = voice_id

        response = requests.post(
            OPENROUTER_SPEECH_URL,
            json=payload,
            headers=headers,
            timeout=120,
        )

        # Some models may reject explicit response_format; retry with provider default.
        if response.status_code == 400 and "response_format" in response.text.lower():
            payload.pop("response_format", None)
            response = requests.post(
                OPENROUTER_SPEECH_URL,
                json=payload,
                headers=headers,
                timeout=120,
            )

        if not response.ok:
            print(f"OpenRouter TTS error ({response.status_code}): {response.text}")
            return False

        content_type = response.headers.get("Content-Type", "")
        return _export_audio_to_wav(
            response.content,
            output_filename,
            content_type=content_type,
            default_format=payload.get("response_format", "mp3"),
        )

    except Exception as e:
        print(f"An error occurred during OpenRouter audio synthesis: {e}")
        traceback.print_exc()
        return False
