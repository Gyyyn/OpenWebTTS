import json
import numpy as np
from kokoro import KPipeline
import soundfile as sf
import torch
from functions.audio import normalize_audio
import config

def kokoro_process_audio(voice, lang, text, output, timings_output=None):

    # If we don't have a set lang, the first letter of the voice name will tell us.
    if lang == False:
        lang = voice[0]
    
    pipeline = KPipeline(lang, device=config.DEVICE)
    generator = pipeline(text, voice)

    sample_rate = 24000
    audio_segments = []
    word_timings = []
    time_offset = 0.0

    for result in generator:
        audio = result.audio if hasattr(result, 'audio') else result[2]
        if hasattr(audio, 'detach'):
            audio_np = audio.detach().cpu().numpy()
        else:
            audio_np = np.asarray(audio)
        audio_segments.append(audio_np)

        tokens = getattr(result, 'tokens', None)
        if tokens:
            for token in tokens:
                start_ts = getattr(token, 'start_ts', None)
                end_ts = getattr(token, 'end_ts', None)
                token_text = getattr(token, 'text', '')
                if start_ts is not None and end_ts is not None and str(token_text).strip():
                    word_timings.append({
                        "word": str(token_text).strip(),
                        "start": round(time_offset + float(start_ts), 4),
                        "end": round(time_offset + float(end_ts), 4),
                    })

        time_offset += len(audio_np) / sample_rate

    if audio_segments:
        full_audio = np.concatenate(audio_segments) if len(audio_segments) > 1 else audio_segments[0]
        sf.write(f'{output}', full_audio, sample_rate)

    # Normalize the audio
    normalize_audio(output)

    if timings_output and word_timings:
        with open(timings_output, 'w', encoding='utf-8') as f:
            json.dump(word_timings, f)