import os
from huggingface_hub import login
import ptts
from functions.audio import normalize_audio
import config


def phonon_process_audio(voice, lang, text, output, hf_token=None):
    token = (config.HF_TOKEN or hf_token or "").strip()
    if token:
        # ptts reads the token from the environment when downloading models.
        os.environ["HF_TOKEN"] = token

    #login(token=token)

    tts = ptts.TTS("hf://gradium/phonon-40m-multilingual", lang=lang, quant="q8")
    tts.save(output, text, voice=voice, token=token)

    normalize_audio(output)
