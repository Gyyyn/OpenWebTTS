import os
import re
import hashlib
import json
import shutil
import tempfile
import time
import base64
import mimetypes
import posixpath
from urllib.parse import unquote
from io import BytesIO
from typing import List, Dict, Optional
import ebooklib
import fitz
import docx
import requests
#import whisper
import pytesseract
from pdf2image import convert_from_bytes
from PIL import Image
from bs4 import BeautifulSoup
from ebooklib import epub
from fastapi import (APIRouter, BackgroundTasks, File, Form, HTTPException, Request, Response, UploadFile, status)
from fastapi.responses import HTMLResponse, JSONResponse, FileResponse
from pydantic import BaseModel, Field
from langdetect import detect

# Import shared objects from app.py
from config import templates, STATIC_DIR, AUDIO_DIR, AUDIO_CACHE_DIR, COQUI_DIR, PIPER_DIR, KOKORO_DIR, USERS_DIR, DEVICE, SECRET_KEY, HF_TOKEN

# Import other function modules
from functions.users import UserManager
from functions.webpage import extract_readable_content
from functions.audiobook import (
    AudiobookWorker,
    build_audiobook_zip,
    compress_podcast_audio,
    recover_interrupted_jobs,
    split_into_chapters,
    _safe_cache_path,
)

# Lazy imports for TTS engines - these will be imported only when needed
def lazy_import_piper():
    from functions.piper import piper_process_audio
    return piper_process_audio

def lazy_import_gemini():
    from functions.gemini import gemini_process_audio, gemini_list_voices
    return gemini_process_audio, gemini_list_voices

def lazy_import_openrouter():
    from functions.openrouter import (
        openrouter_process_audio,
        openrouter_list_voices,
        openrouter_list_models,
    )
    return openrouter_process_audio, openrouter_list_voices, openrouter_list_models

def lazy_import_coqui():
    from functions.coqui import coqui_process_audio, save_voice_sample
    return coqui_process_audio, save_voice_sample

def lazy_import_kokoro():
    from functions.kokoro import kokoro_process_audio
    return kokoro_process_audio

def lazy_import_kitten():
    from functions.kitten import kitten_process_audio
    return kitten_process_audio

def lazy_import_chatterbox():
    from functions.chatterbox import chatterbox_process_audio
    return chatterbox_process_audio

def lazy_import_phonon():
    from functions.phonon import phonon_process_audio
    return phonon_process_audio

router = APIRouter()

# --- Pydantic Models ---
class DetectLangRequest(BaseModel):
    text: str

class SynthesizeRequest(BaseModel):
    engine: str
    lang: Optional[str] = 'en'
    voice: str
    text: str
    api_key: Optional[str] = None
    hf_token: Optional[str] = None
    model: Optional[str] = None
    model: Optional[str] = None

class Voice(BaseModel):
    id: str
    name: str

class PdfText(BaseModel):
    text: str

class PiperVoice(BaseModel):
    key: str
    URL: str

class KokoroVoice(BaseModel):
    key: str
    URL: str

class SpeechToTextResponse(BaseModel):
    text: str
    language: Optional[str] = None

class BookData(BaseModel):
    title: str
    content: str
    is_pdf: bool = False

class ReadWebsiteRequest(BaseModel):
    url: str

# --- Helper Functions ---

def check_model_directories():
    directories = [COQUI_DIR, PIPER_DIR, KOKORO_DIR]
    
    missing_directories = [directory for directory in directories if not os.path.exists(directory)]
    
    if missing_directories:
        print(f"Directories do not exist: {missing_directories}")
        print("Creating the necessary directories...")
        
        for directory in missing_directories:
            os.makedirs(directory, exist_ok=True)
        return True
    
    return False

# --- Voice Listing ---

# Coqui doesn't need model files, but we do list .wavs
# that are used for voice cloning.
def get_coqui_voices() -> List[Voice]:
    voices = []
    if not os.path.exists(COQUI_DIR):
        return voices
    for file_name in os.listdir(COQUI_DIR):
        if file_name.endswith(".wav"):
            voice_id = file_name.replace(".wav", "")
            voices.append(Voice(id=voice_id, name=f"{voice_id}"))
    return voices

# Piper's models are just .onnx files.
def get_piper_voices() -> List[Voice]:
    voices = []
    if not os.path.exists(PIPER_DIR):
        return voices
    for file_name in os.listdir(PIPER_DIR):
        if file_name.endswith(".onnx"):
            voice_id = file_name.replace(".onnx", "")
            voices.append(Voice(id=voice_id, name=f"{voice_id}"))
    return voices

# Kokoro uses .pt for models files
def get_kokoro_voices() -> List[Voice]:
    voices = []
    if not os.path.exists(KOKORO_DIR):
        return voices
    for file_name in os.listdir(KOKORO_DIR):
        if file_name.endswith(".pt"):
            voice_id = file_name.replace(".pt", "")
            voices.append(Voice(id=voice_id, name=f"{voice_id}"))
    return voices

# Kitten doesn't need model files. And currently
# has a limited selection of voices.
def get_kitten_voices() -> List[Voice]:
    output = []
    voices = [
        "expr-voice-2-m",
        "expr-voice-2-f",
        "expr-voice-3-m",
        "expr-voice-3-f", 
        "expr-voice-4-m",
        "expr-voice-4-f",
        "expr-voice-5-m",
        "expr-voice-5-f"
    ]

    for voice in voices:
        output.append(Voice(id=voice, name=f"{voice}"))

    return output

# Get from HuggingFace.
def get_phonon_voices(hf_token: Optional[str] = None) -> List[Voice]:
    voices = []
    cache_dir = os.path.join(tempfile.gettempdir(), "openwebtts_cache")
    os.makedirs(cache_dir, exist_ok=True)
    cache_file = os.path.join(cache_dir, "phonon_voices.jsonl")
    one_day_seconds = 86400

    url = "https://huggingface.co/gradium/phonon-voices/raw/main/voices.jsonl"

    need_download = True
    if os.path.exists(cache_file):
        file_age = time.time() - os.path.getmtime(cache_file)
        if file_age < one_day_seconds:
            need_download = False

    if need_download:
        token = (hf_token or HF_TOKEN or "").strip()
        headers = {"Authorization": f"Bearer {token}"} if token else None
        try:
            response = requests.get(url, headers=headers, timeout=10)
            if response.status_code == 200:
                with open(cache_file, "w", encoding="utf-8") as f:
                    f.write(response.text)
        except Exception as e:
            print(f"Error fetching phonon voices from Hugging Face: {e}")

    if os.path.exists(cache_file):
        try:
            with open(cache_file, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    data = json.loads(line)
                    name = data.get("name")
                    lang = data.get("language")
                    if name:
                        voices.append(Voice(id=name, name=f"{lang} - {name}"))
        except Exception as e:
            print(f"Error reading cached phonon voices: {e}")

    return voices

# "Gemini Voice", or Google Cloud Text-To-Speech requires a service account 
# JSON file, or the enviroment variable to authenticate with Google Cloud.
def get_gemini_voices(api_key: str) -> List[Voice]:
    output = []
    
    # The 'api_key' parameter should be the file path to your Google Cloud service account JSON file.
    credentials_path = None
    if api_key:
        if os.path.exists(api_key):
            credentials_path = api_key
        else:
            print(f"WARNING: The provided api_key='{api_key}' is not a valid file path. Trying to fall back on environment variables.")
    
    # Lazy import Gemini functions
    _, gemini_list_voices = lazy_import_gemini()
    voices = gemini_list_voices(credentials_json_path=credentials_path)

    for voice in voices:
        # Also adding the language code to the name for better user experience
        lang_code = voice.language_codes[0] if voice.language_codes else 'unknown'
        output.append(Voice(id=voice.name, name=f"{voice.name} ({lang_code})"))

    if not voices:
         print("---")
         print("DEBUG: Gemini voices list is empty. This is likely a credential issue.")
         print("Please check the following:")
         print("1. If using the 'api_key' parameter, ensure it's a VALID PATH to your service account JSON file.")
         print("2. If not using 'api_key', ensure the GOOGLE_APPLICATION_CREDENTIALS environment variable is set correctly.")
         print("3. Ensure the service account has the 'Cloud Text-to-Speech API' enabled in your Google Cloud project.")
         print("4. Check the server logs for any specific authentication errors from the Google Cloud client library.")
         print("---")

    return output

def get_openrouter_voices(api_key: Optional[str] = None, model: Optional[str] = None) -> List[Voice]:
    _, openrouter_list_voices, _ = lazy_import_openrouter()
    voices = openrouter_list_voices(api_key=api_key, model=model)
    return [Voice(id=v["id"], name=v["name"]) for v in voices]

# -------------------------
# --- Speech Generation ---
# -------------------------

def _generate_audio_file(request: SynthesizeRequest, output_path: str):

    # Clean non UTF-8
    clean_text = request.text.encode("utf-8", errors="surrogatepass").decode(
        "utf-8", errors="replace"
    )

    final_output_path = output_path
    final_timings_path = os.path.splitext(final_output_path)[0] + ".json"
    temp_path = os.path.join(
        os.path.dirname(final_output_path),
        f".tmp_{os.path.basename(final_output_path)}",
    )
    temp_timings_path = os.path.join(
        os.path.dirname(final_timings_path),
        f".tmp_{os.path.basename(final_timings_path)}",
    )
    output_path = temp_path

    try:
        # ---
        # Process audio with Piper
        # ---
        if request.engine == "piper":
            model_path = os.path.join(PIPER_DIR, f"{request.voice}.onnx")
            piper_process_audio = lazy_import_piper()
            piper_process_audio(model_path, request.lang, clean_text, output_path)
        # ---
        # Process audio with Coqui
        # ---
        elif request.engine == 'coqui':
            voice_path = os.path.join(COQUI_DIR, f"{request.voice}.wav")
            coqui_process_audio, _ = lazy_import_coqui()
            coqui_process_audio(voice_path, request.lang, clean_text, output_path)
        elif request.engine == 'chatterbox':
            voice_path = os.path.join(COQUI_DIR, f"{request.voice}.wav")
            chatterbox_process_audio = lazy_import_chatterbox()
            chatterbox_process_audio(voice_path, request.lang, clean_text, output_path)
        # ---
        # Process audio with Kokoro
        # ---
        elif request.engine == "kokoro":
            kokoro_process_audio = lazy_import_kokoro()
            kokoro_process_audio(request.voice, False, clean_text, output_path, timings_output=temp_timings_path)
        # ---
        # Process audio with Google Cloud TTS
        # ---
        elif request.engine == "gemini":
            env_creds = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
            gemini_process_audio, _ = lazy_import_gemini()

            if request.api_key and os.path.exists(request.api_key):
                print(f"Found '{request.api_key}', using it for authentication.")
                gemini_process_audio(
                    text=clean_text,
                    voice=request.voice,
                    output_filename=output_path,
                    credentials_json_path=request.api_key,
                )
            elif env_creds:
                print("Found GOOGLE_APPLICATION_CREDENTIALS environment variable, using it for authentication.")
                # No need to pass the path, the function will find it automatically
                gemini_process_audio(
                    text=request.text,
                    voice=request.voice,
                    output_filename=output_path,
                )
            else:
                if request.api_key:
                    print(f"Configured credentials path not found: '{request.api_key}'")
                print("-" * 80)
                print("WARNING: Could not find credentials.")
                print("This script requires authentication to work.")
                print("\nPlease do one of the following:")
                print("1. Set your API Key / credentials path in the config screen.")
                print("OR")
                print("2. Set the GOOGLE_APPLICATION_CREDENTIALS environment variable.")
                print("-" * 80)
        # ---
        # Process audio with OpenRouter TTS
        # ---
        elif request.engine == "openrouter":
            env_key = os.environ.get("OPENROUTER_API_KEY")
            openrouter_process_audio, _, _ = lazy_import_openrouter()
            resolved_key = request.api_key or env_key

            if resolved_key:
                openrouter_process_audio(
                    text=clean_text,
                    voice=request.voice,
                    lang=request.lang,
                    output_filename=output_path,
                    api_key=resolved_key,
                    model=request.model,
                )
            else:
                print("-" * 80)
                print("WARNING: Could not find OpenRouter API key.")
                print("Please set your OpenRouter API key in the config screen or set OPENROUTER_API_KEY.")
                print("-" * 80)
        # ---
        # Process audio with Kitten
        # ---
        elif request.engine == "kitten":
            kitten_process_audio = lazy_import_kitten()
            kitten_process_audio(request.voice, False, clean_text, output_path)

        # ---
        # Process audio with Kitten
        # ---
        elif request.engine == "phonon":
            phonon_process_audio = lazy_import_phonon()
            phonon_process_audio(request.voice, request.lang, clean_text, output_path, hf_token=request.hf_token)
        # ---
        # Or fail.
        # ---
        else:
            raise ValueError("Unsupported TTS engine.")

        if os.path.exists(temp_path):
            os.replace(temp_path, final_output_path)
        if os.path.exists(temp_timings_path):
            os.replace(temp_timings_path, final_timings_path)
    except Exception as e:
        print(f"Error generating audio for engine {request.engine}: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to generate audio. Reason: {str(e)}")
    finally:
        if os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                pass

# --- Standard routes ---

@router.get("/", response_class=HTMLResponse)
async def read_root(request: Request):
    os.makedirs(AUDIO_DIR, exist_ok=True)
    os.makedirs(AUDIO_CACHE_DIR, exist_ok=True)
    return templates.TemplateResponse(request, "index.html")

@router.get("/config", response_class=HTMLResponse)
async def read_config(request: Request):
    return templates.TemplateResponse(request, "config.html")

@router.get("/terms", response_class=HTMLResponse)
async def read_terms(request: Request):
    return templates.TemplateResponse(request, "terms.html")

@router.get("/privacy", response_class=HTMLResponse)
async def read_privacy(request: Request):
    return templates.TemplateResponse(request, "privacy.html")

# -----------------------
# ---  API Endpoints  ---
# -----------------------

@router.get("/api/piper_voices")
async def get_piper_voices_from_hf():
    try:
        response = requests.get("https://huggingface.co/rhasspy/piper-voices/raw/main/voices.json")
        response.raise_for_status()
        return JSONResponse(content=response.json())
    except requests.exceptions.RequestException as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch voices from Hugging Face: {e}")

@router.post("/api/download_piper_voice")
async def download_piper_voice(voice: PiperVoice):    
    check_model_directories()
    try:
        voice_url = voice.URL
        url = f"{voice_url}"
        response = requests.get(url, stream=True)
        response.raise_for_status()
        model_path = os.path.join(PIPER_DIR, f"{voice.key}.onnx")
        with open(model_path, "wb") as f:
            for chunk in response.iter_content(chunk_size=8192):
                f.write(chunk)
        config_url = f"{voice_url}.json"
        config_response = requests.get(config_url)
        config_response.raise_for_status()
        config_path = os.path.join(PIPER_DIR, f"{voice.key}.onnx.json")
        with open(config_path, "wb") as f:
            f.write(config_response.content)
        return JSONResponse(content={"message": f"Successfully downloaded {voice.key}"})
    except requests.exceptions.RequestException as e:
        raise HTTPException(status_code=500, detail=f"Failed to download voice: {e}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"An unexpected error occurred: {e}")

@router.post("/api/download_kokoro_voice")
async def download_kokoro_voice(voice: KokoroVoice):    
    check_model_directories()
    try:
        response = requests.get(voice.URL, stream=True)
        response.raise_for_status()
        model_path = os.path.join(KOKORO_DIR, f"{voice.key}")
        with open(model_path, "wb") as f:
            for chunk in response.iter_content(chunk_size=8192):
                f.write(chunk)
        return JSONResponse(content={"message": f"Successfully downloaded {voice.key}"})
    except requests.exceptions.RequestException as e:
        raise HTTPException(status_code=500, detail=f"Failed to download voice: {e}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"An unexpected error occurred: {e}")

@router.post("/api/voice_cloning")
async def voice_cloning(file: UploadFile = File(...)):    
    if not file.filename:
        raise HTTPException(status_code=400, detail="No file provided")

    if not file.content_type == "audio/wav":
         print(f"Warning: Received file with content type {file.content_type}, expected audio/wav.")

    try:
        audio_content = await file.read()
        
        # Lazy import Coqui functions
        _, save_voice_sample = lazy_import_coqui()
        saved_path = save_voice_sample(audio_content, file.filename)
        
        return JSONResponse(content={"message": f"Voice sample saved successfully as {os.path.basename(saved_path)}"}, status_code=200)

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to save voice sample. Reason: {str(e)}")

@router.get("/api/openrouter_models", response_model=List[Voice])
async def list_openrouter_models(api_key: Optional[str] = None):
    _, _, openrouter_list_models = lazy_import_openrouter()
    models = openrouter_list_models(api_key=api_key)
    return [Voice(id=m["id"], name=m["name"]) for m in models]

@router.get("/api/voices", response_model=List[Voice])
async def list_voices(engine: str, api_key: Optional[str] = None, hf_token: Optional[str] = None, model: Optional[str] = None):
    
    if engine == "coqui":
        return get_coqui_voices()
    elif engine == "chatterbox":
        return get_coqui_voices()
    elif engine == "piper":
        return get_piper_voices()
    elif engine == "kokoro":
        return get_kokoro_voices()
    elif engine == "kitten":
        return get_kitten_voices()
    elif engine == "phonon":
        return get_phonon_voices(hf_token=hf_token)
    elif engine == "gemini":
        return get_gemini_voices(api_key=api_key)
    elif engine == "openrouter":
        return get_openrouter_voices(api_key=api_key, model=model)
    else:
        return []

@router.post("/api/synthesize")
async def synthesize_speech(request: SynthesizeRequest, background_tasks: BackgroundTasks):
    if not request.text.strip():
        raise HTTPException(status_code=400, detail="Text cannot be empty.")
    hash_input = f"{request.text}-{request.voice}-{request.engine}-{request.model or ''}"
    unique_hash = hashlib.sha256(hash_input.encode('utf-8')).hexdigest()
    output_filename = f"{unique_hash}.wav"
    output_path = os.path.join(AUDIO_CACHE_DIR, output_filename)
    audio_url = f"/static/audio_cache/{output_filename}"
    if os.path.exists(output_path):
        return JSONResponse(content={"audio_url": audio_url, "status": "ready"})
    else:
        background_tasks.add_task(_generate_audio_file, request, output_path)
        return JSONResponse(content={"audio_url": audio_url, "status": "generating"})

OCR_CACHE_DIR = os.path.join(tempfile.gettempdir(), "openwebtts_ocr_cache")
os.makedirs(OCR_CACHE_DIR, exist_ok=True)

def _perform_ocr(pdf_bytes: bytes, task_id: str):
    """Background task to perform OCR and save the result."""
    try:
        missing = []
        if not shutil.which("pdftoppm"):
            missing.append("poppler (pdftoppm)")
        if not shutil.which("tesseract"):
            missing.append("tesseract-ocr")
        if missing:
            raise RuntimeError(
                f"OCR requires {', '.join(missing)} to be installed and on PATH. "
                "See BUILD.md for installation instructions."
            )

        images = convert_from_bytes(pdf_bytes)
        ocr_text = ""
        for image in images:
            ocr_text += pytesseract.image_to_string(image)
        
        result_path = os.path.join(OCR_CACHE_DIR, f"{task_id}.txt")
        with open(result_path, "w", encoding="utf-8") as f:
            f.write(ocr_text)
        print(f"OCR for task {task_id} completed. Result saved to {result_path}")
    except Exception as e:
        print(f"Error during OCR for task {task_id}: {e}")
        result_path = os.path.join(OCR_CACHE_DIR, f"{task_id}.error")
        with open(result_path, "w", encoding="utf-8") as f:
            f.write(str(e))

@router.post("/api/read_pdf")
async def read_pdf(file: UploadFile = File(...), background_tasks: BackgroundTasks = None):
    if not file.filename.endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Invalid file type. Please upload a PDF.")
    try:
        pdf_bytes = await file.read()
        pdf_document = fitz.open(stream=pdf_bytes, filetype="pdf")
        text = ""
        for page_num in range(len(pdf_document)):
            page = pdf_document.load_page(page_num)
            text += page.get_text()

        if text.strip():
            print("Extracted text directly from PDF.")
            return JSONResponse(content={"status": "completed", "text": text})

        # If text is empty, perform OCR in the background
        print("No text in PDF, starting OCR in background.")
        
        # Generate a unique ID for this task
        task_id = hashlib.sha256(pdf_bytes).hexdigest()
        
        # Check if result already exists (e.g. from a previous run)
        result_path = os.path.join(OCR_CACHE_DIR, f"{task_id}.txt")
        if os.path.exists(result_path):
            with open(result_path, "r", encoding="utf-8") as f:
                ocr_text = f.read()
            return JSONResponse(content={"status": "completed", "text": ocr_text})

        if background_tasks:
            background_tasks.add_task(_perform_ocr, pdf_bytes, task_id)
        
        return JSONResponse(content={"status": "ocr_started", "task_id": task_id})

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to read PDF. Reason: {str(e)}")

@router.get("/api/ocr_result/{task_id}")
async def get_ocr_result(task_id: str):
    result_path = os.path.join(OCR_CACHE_DIR, f"{task_id}.txt")
    error_path = os.path.join(OCR_CACHE_DIR, f"{task_id}.error")

    if os.path.exists(result_path):
        with open(result_path, "r", encoding="utf-8") as f:
            text = f.read()
        return JSONResponse(content={"status": "completed", "text": text})
    elif os.path.exists(error_path):
        with open(error_path, "r", encoding="utf-8") as f:
            error_message = f.read()
        return JSONResponse(content={"status": "failed", "detail": error_message})
    else:
        return JSONResponse(content={"status": "processing"})

@router.post("/api/read_epub", response_model=PdfText)
async def read_epub(file: UploadFile = File(...)):
    if not file.filename.endswith((".epub", ".opf")):
        raise HTTPException(status_code=400, detail="Invalid file type. Please upload an EPUB file.")
    try:
        epub_bytes = await file.read()
        with tempfile.NamedTemporaryFile(delete=False, suffix=".epub") as temp_epub_file:
            temp_epub_file.write(epub_bytes)
            temp_epub_path = temp_epub_file.name
        try:
            book = epub.read_epub(temp_epub_path)

            # Build a lookup of every image/resource in the EPUB keyed
            # by its internal path so we can resolve <img src="…"> refs.
            image_map = {}  # normalised EPUB path → data-URI
            image_map_lower = {}
            for item in book.get_items():
                media_type = (getattr(item, 'media_type', '') or '').lower()
                is_image_item = (
                    item.get_type() == ebooklib.ITEM_IMAGE
                    or (item.get_type() == ebooklib.ITEM_COVER and not media_type.startswith(('application/xhtml', 'text/html')))
                    or media_type.startswith('image/')
                )
                if is_image_item:
                    fname = item.get_name().replace('\\', '/')  # e.g. "OEBPS/Images/fig1.png"
                    mime = media_type or mimetypes.guess_type(fname)[0] or 'application/octet-stream'
                    b64 = base64.b64encode(item.content).decode('ascii')
                    data_uri = f"data:{mime};base64,{b64}"
                    # Store under every useful variant of the path so
                    # relative, absolute-looking, and flat references all
                    # resolve.  E.g. for "OEBPS/Images/fig.png" we store:
                    #   OEBPS/Images/fig.png
                    #   Images/fig.png   (without top-level directory)
                    #   fig.png          (basename only)
                    norm = posixpath.normpath(unquote(fname))
                    variants = [norm, posixpath.basename(norm)]
                    parts = norm.split('/')
                    for i in range(1, len(parts)):
                        variants.append('/'.join(parts[i:]))
                    for key in variants:
                        image_map[key] = data_uri
                        image_map_lower[key.lower()] = data_uri

            full_html = []
            for item in book.get_items():
                if item.get_type() == ebooklib.ITEM_DOCUMENT:
                    soup = BeautifulSoup(item.content, 'html.parser')
                    # Strip tags whose content can leak onto the host page:
                    # scripts, stylesheets, and external resources.
                    for tag in soup.find_all(['script', 'style', 'link']):
                        tag.decompose()
                    # Remove event-handler attributes (onclick, onerror, …).
                    for tag in soup.find_all(True):
                        for attr in list(tag.attrs):
                            if attr.startswith('on'):
                                del tag[attr]

                    # Rewrite image src attributes to inline data-URIs so
                    # they render without a separate server endpoint.
                    doc_dir = posixpath.dirname(item.get_name().replace('\\', '/'))

                    def _resolve_to_data_uri(src):
                        """Try every reasonable interpretation of *src* and
                        return the matching data-URI, or None."""
                        clean_src = unquote(src.split('#', 1)[0].split('?', 1)[0]).replace('\\', '/')
                        if not clean_src or clean_src.startswith(('data:', 'http://', 'https://')):
                            return None
                        resolved = posixpath.normpath(posixpath.join(doc_dir, clean_src))
                        candidates = [
                            resolved,
                            clean_src.lstrip('/'),
                            re.sub(r'^(\.\./)+', '', resolved),
                            posixpath.basename(clean_src),
                        ]
                        for candidate in candidates:
                            if candidate in image_map:
                                return image_map[candidate]
                            lower = candidate.lower()
                            if lower in image_map_lower:
                                return image_map_lower[lower]
                        return None

                    for img in soup.find_all('img', src=True):
                        data_uri = _resolve_to_data_uri(img['src'])
                        if data_uri:
                            img['src'] = data_uri

                    # Also handle SVG <image xlink:href="…"> references.
                    for img in soup.find_all('image'):
                        for href_attr in ('xlink:href', 'href'):
                            if img.get(href_attr):
                                data_uri = _resolve_to_data_uri(img[href_attr])
                                if data_uri:
                                    img[href_attr] = data_uri

                    # Use only the <body> content so stray <html>/<head>
                    # wrappers don't end up in the page.
                    body = soup.find('body')
                    full_html.append(str(body) if body else str(soup))
            return PdfText(text="\n".join(full_html))
        finally:
            os.unlink(temp_epub_path)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to read EPUB. Reason: {str(e)}")

@router.post("/api/read_docx", response_model=PdfText)
async def read_docx(file: UploadFile = File(...)):
    if not file.filename.endswith(".docx"):
        raise HTTPException(status_code=400, detail="Invalid file type. Please upload a DOCX file.")
    try:
        docx_bytes = await file.read()
        doc = docx.Document(BytesIO(docx_bytes))
        full_text = []
        for para in doc.paragraphs:
            full_text.append(para.text)
        return PdfText(text="\n".join(full_text))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to read DOCX. Reason: {str(e)}")

@router.get("/api/clear_cache")
async def clear_cache():
    try:
        shutil.rmtree(AUDIO_CACHE_DIR)
        os.makedirs(AUDIO_CACHE_DIR)
        return JSONResponse(content={"message": "Cache cleared."})
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to clear cache. Reason: {str(e)}")

@router.post("/api/speech_to_text", response_model=SpeechToTextResponse)
async def speech_to_text(file: UploadFile = File(...)):
    if not file.filename:
        raise HTTPException(status_code=400, detail="No file provided")
    audio_extensions = {'.wav', '.mp3', '.m4a', '.flac', '.ogg', '.webm', '.aac', '.mp4'}
    file_extension = os.path.splitext(file.filename.lower())[1]
    if file_extension not in audio_extensions:
        raise HTTPException(status_code=400, detail=f"Invalid file type. Supported formats: {', '.join(audio_extensions)}")
    try:
        audio_content = await file.read()
        with tempfile.NamedTemporaryFile(delete=False, suffix=file_extension) as temp_audio_file:
            temp_audio_file.write(audio_content)
            temp_audio_path = temp_audio_file.name
        try:
            model = whisper.load_model("tiny")
            result = model.transcribe(temp_audio_path)
            transcribed_text = result["text"].strip()
            detected_language = result.get("language", None)
            return SpeechToTextResponse(text=transcribed_text, language=detected_language)
        finally:
            if os.path.exists(temp_audio_path):
                os.unlink(temp_audio_path)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to transcribe audio. Reason: {str(e)}")

def get_folder_size(folder_path):
    total_size = 0
    for dirpath, dirnames, filenames in os.walk(folder_path):
        for f in filenames:
            fp = os.path.join(dirpath, f)
            if not os.path.islink(fp):
                total_size += os.path.getsize(fp)
    return total_size

@router.get("/api/cache_size")
async def get_cache_size():
    try:
        size_in_bytes = get_folder_size(AUDIO_CACHE_DIR)
        size_in_mb = size_in_bytes / (1024 * 1024)
        return JSONResponse(content={"cache_size_mb": f"{size_in_mb:.2f} MB"})
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to get cache size. Reason: {str(e)}")

# -----------------------
# --- User Management ---
# -----------------------
user_manager = UserManager(USERS_DIR, secret_key=SECRET_KEY)

def _synthesize_audiobook_chunk(payload: dict, output_path: str) -> None:
    req = SynthesizeRequest(
        engine=payload["engine"],
        voice=payload["voice"],
        lang=payload.get("lang") or "en",
        text=payload["text"],
        api_key=payload.get("api_key"),
        hf_token=payload.get("hf_token"),
        model=payload.get("model"),
    )
    _generate_audio_file(req, output_path)

audiobook_worker = AudiobookWorker(
    audio_cache_dir=AUDIO_CACHE_DIR,
    user_manager=user_manager,
    synthesize_fn=_synthesize_audiobook_chunk,
)
recover_interrupted_jobs(USERS_DIR, user_manager)

def get_current_user(request: Request) -> Optional[str]:
    """Extract authenticated username from Bearer header, cookie, or custom header."""
    auth_header = request.headers.get("Authorization")
    token = None
    if auth_header and auth_header.startswith("Bearer "):
        token = auth_header[7:].strip()
    if not token:
        token = request.cookies.get("session_token")
    if not token:
        token = request.headers.get("X-Auth-Token")

    if not token:
        return None

    username = user_manager.verify_session(token)
    if username and user_manager.user_exists(username):
        return username
    return None

def require_current_user(request: Request) -> str:
    user = get_current_user(request)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required. Please log in."
        )
    return user

def require_authorized_user(username: str, request: Request) -> str:
    current_user = require_current_user(request)
    if current_user != username:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: You do not have permission to access or modify another user's data."
        )
    return current_user

class UserCreate(BaseModel):
    username: str
    password: str

class UserLogin(BaseModel):
    username: str
    password: str

class PodcastGenerate(BaseModel):
    title: str
    text: str
    engine: str
    voice: str
    lang: Optional[str] = 'en'
    api_key: Optional[str] = None
    hf_token: Optional[str] = None
    model: Optional[str] = None

class PodcastProgressUpdate(BaseModel):
    chapter_index: int = 0
    position_sec: float = 0.0
    duration_sec: Optional[float] = None
    playback_rate: Optional[float] = 1.0
    completed: Optional[bool] = False

class BookUpdate(BaseModel):
    title: Optional[str] = None
    content: Optional[str] = None
    is_pdf: Optional[bool] = None
    ocr_text: Optional[str] = None

@router.post("/api/read_website", response_model=PdfText)
async def read_website(request: ReadWebsiteRequest):
    try:
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36"
        }
        response = requests.get(request.url, headers=headers)
        response.raise_for_status()  # Raise an exception for HTTP errors
        content_type = response.headers.get("content-type", "")
        from_encoding = (
            response.encoding
            if re.search(r"charset\s*=", content_type, re.IGNORECASE)
            else None
        )
        content = extract_readable_content(response.content, from_encoding=from_encoding)
        return PdfText(text=content)
    except requests.exceptions.RequestException as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch website content: {e}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to read website. Reason: {str(e)}")

@router.post("/api/detect_lang")
async def detect_lang(request: DetectLangRequest):
    try:
        lang = detect(request.text)
        return JSONResponse(content={"language": lang})
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to detect language. Reason: {str(e)}")

@router.post("/api/users/create")
async def create_user_route(user: UserCreate):
    success, message = user_manager.create_user(user.username, user.password)
    if not success:
        raise HTTPException(status_code=400, detail=message)
    return {"message": message}

@router.post("/api/users/login")
async def login_route(user: UserLogin, response: Response):
    success, data = user_manager.authenticate_user(user.username, user.password)
    if not success:
        raise HTTPException(status_code=401, detail=data)

    token = user_manager.create_session(data["username"])
    response.set_cookie(
        key="session_token",
        value=token,
        httponly=True,
        samesite="lax",
        max_age=7 * 86400,
        path="/"
    )
    return {
        "message": "Login successful",
        "username": data["username"],
        "token": token
    }

@router.post("/api/users/logout")
async def logout_route(response: Response, request: Request):
    token = request.cookies.get("session_token")
    if token:
        user_manager.revoke_session(token)
    response.delete_cookie(key="session_token", path="/")
    return {"message": "Logged out successfully"}

@router.get("/api/users/me")
async def get_me_route(request: Request):
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")
    big_ears = False
    try:
        user_file = user_manager._get_user_file(user)
        if os.path.exists(user_file):
            file_age_seconds = time.time() - min(os.path.getctime(user_file), os.path.getmtime(user_file))
            big_ears = file_age_seconds > (360 * 86400)
    except Exception:
        big_ears = False
    return {"username": user, "big_ears": big_ears}

# -----------------------------
# --- Users Book Management ---
# -----------------------------
@router.get("/api/users/{username}/books")
async def get_books_route(username: str, request: Request):
    require_authorized_user(username, request)
    books = user_manager.get_books(username)
    return {"books": books}

@router.post("/api/users/{username}/books")
async def add_book_route(username: str, book: BookData, request: Request):
    require_authorized_user(username, request)
    success, book_id = user_manager.add_book(username, book.dict())
    if not success:
        raise HTTPException(status_code=404, detail="User not found")
    return {"message": "Book added successfully.", "book_id": book_id}

@router.get("/api/users/{username}/pdfs")
async def get_user_pdfs_route(username: str, request: Request):
    require_authorized_user(username, request)
    pdfs = user_manager.get_pdf_books(username)
    return {"pdfs": pdfs}

@router.post("/api/users/{username}/pdfs")
async def upload_pdf_route(username: str, request: Request, file: UploadFile = File(...), content: str = Form(...)):
    require_authorized_user(username, request)
    if not file.filename.endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Invalid file type. Only PDF files are supported.")

    pdf_content = await file.read()
    # Sanitize the content (which is the desired filename) to prevent path traversal
    sanitized_content = os.path.basename(content) # Ensures only the filename part is used
    if not sanitized_content or sanitized_content in ('.', '..'):
        raise HTTPException(status_code=400, detail="Invalid file name.")
    filename_with_ext = f"{sanitized_content}.pdf"

    try:
        # Save the PDF to the user's folder and get the absolute path on the server
        absolute_pdf_path = user_manager.save_pdf_to_user_folder(username, filename_with_ext, pdf_content)
        
        # Construct the URL that the frontend will use to fetch the PDF
        pdf_fetch_url = f"/api/users/{username}/pdfs/{filename_with_ext}"

        # Save book metadata to user's JSON with the fetch URL as content
        book_data = {"title": sanitized_content, "content": pdf_fetch_url, "is_pdf": True}
        success, book_id = user_manager.add_book(username, book_data)
        if not success:
            # If book metadata fails to save, attempt to remove the uploaded PDF file
            if os.path.exists(absolute_pdf_path):
                os.unlink(absolute_pdf_path)
            raise HTTPException(status_code=500, detail="Failed to record PDF in user's books.")

        return JSONResponse(content={
            "message": "PDF uploaded and saved successfully.",
            "book_id": book_id,
            "path": pdf_fetch_url  # Return the fetch URL to the frontend
        })
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to save PDF: {str(e)}")

@router.get("/api/users/{username}/pdfs/{filename}")
async def get_user_pdf(username: str, filename: str, request: Request):
    require_authorized_user(username, request)
    sanitized_filename = os.path.basename(filename)
    if not sanitized_filename or sanitized_filename in ('.', '..'):
        raise HTTPException(status_code=400, detail="Invalid filename.")

    user_folder = os.path.abspath(user_manager._get_user_folder(username, create=False))
    user_pdf_path = os.path.abspath(os.path.join(user_folder, sanitized_filename))

    if not user_pdf_path.startswith(user_folder + os.sep):
        raise HTTPException(status_code=400, detail="Invalid file path.")

    if not os.path.exists(user_pdf_path):
        raise HTTPException(status_code=404, detail="PDF not found.")

    return FileResponse(user_pdf_path, media_type="application/pdf")

# --------------------------------
# --- Users Podcast Management ---
# --------------------------------
@router.get("/api/users/{username}/podcasts")
async def get_podcasts_route(username: str, request: Request):
    require_authorized_user(username, request)
    podcasts = user_manager.get_podcasts(username)
    return {"podcasts": podcasts}

@router.delete("/api/users/{username}/books/{book_id}")
async def delete_book_route(username: str, book_id: str, request: Request):
    require_authorized_user(username, request)
    # When deleting a book, check if it's a PDF and remove the file from the server
    user_data = user_manager.get_user_data(username)
    if user_data and book_id in user_data.get('books', {}):
        book_to_delete = user_data['books'][book_id]
        if book_to_delete.get('is_pdf') and book_to_delete.get('content'):
            # Extract filename from the URL to construct the absolute path
            pdf_url = book_to_delete['content']
            filename = os.path.basename(pdf_url)
            user_folder = os.path.abspath(user_manager._get_user_folder(username, create=False))
            pdf_absolute_path = os.path.abspath(os.path.join(user_folder, filename))
            
            if pdf_absolute_path.startswith(user_folder + os.sep) and os.path.exists(pdf_absolute_path):
                os.unlink(pdf_absolute_path) # Delete the actual PDF file
                print(f"Deleted PDF file: {pdf_absolute_path}")

    success = user_manager.delete_book(username, book_id)
    if not success:
        raise HTTPException(status_code=404, detail="Book not found or user does not exist.")
    return {"message": "Book deleted successfully."}

@router.delete("/api/users/{username}/podcasts/{podcast_id}")
async def delete_podcast_route(username: str, podcast_id: str, request: Request):
    require_authorized_user(username, request)
    user_data = user_manager.get_user_data(username)
    podcasts = user_data.get('podcasts', {}) if user_data else {}
    podcast_to_delete = podcasts.get(podcast_id)
    if not podcast_to_delete:
        raise HTTPException(status_code=404, detail="Audiobook not found or user does not exist.")

    audiobook_worker.request_pause(username, podcast_id)
    audio_url = podcast_to_delete.get('audio_url')
    success = user_manager.delete_podcast(username, podcast_id)
    if not success:
        raise HTTPException(status_code=404, detail="Audiobook not found or user does not exist.")

    # Remove per-audiobook chunk/chapter directory if present
    podcast_dir = audiobook_worker.get_podcast_dir(podcast_id)
    if os.path.isdir(podcast_dir):
        try:
            shutil.rmtree(podcast_dir)
        except OSError as e:
            print(f"Failed to delete audiobook directory {podcast_dir}: {e}")

    # Remove legacy single cached audio file if no other audiobook for this user references it
    if audio_url and isinstance(audio_url, str) and audio_url.startswith("/static/audio_cache/"):
        remaining_urls = {
            p.get('audio_url')
            for pid, p in podcasts.items()
            if pid != podcast_id and p.get('audio_url')
        }
        if audio_url not in remaining_urls:
            filename = os.path.basename(audio_url)
            cache_root = os.path.abspath(AUDIO_CACHE_DIR)
            audio_path = os.path.abspath(os.path.join(cache_root, filename))
            if audio_path.startswith(cache_root + os.sep) and os.path.exists(audio_path):
                try:
                    os.unlink(audio_path)
                except OSError as e:
                    print(f"Failed to delete cached audiobook file {audio_path}: {e}")

    return {"message": "Audiobook deleted successfully."}

@router.patch("/api/users/{username}/books/{book_id}")
async def edit_book_route(username: str, book_id: str, book_update: BookUpdate, request: Request):
    require_authorized_user(username, request)
    update_data = book_update.dict(exclude_unset=True)
    if not update_data:
        raise HTTPException(status_code=400, detail="No update data provided.")
    success = user_manager.edit_book(username, book_id, update_data)
    if not success:
        raise HTTPException(status_code=404, detail="Book not found.")
    return {"message": "Book updated successfully."}

@router.post("/api/users/{username}/podcast")
async def generate_podcast_route(username: str, podcast: PodcastGenerate, request: Request):
    require_authorized_user(username, request)
    if not podcast.text.strip():
        raise HTTPException(status_code=400, detail="Audiobook text cannot be empty.")

    chapters = split_into_chapters(podcast.text)
    if not chapters:
        raise HTTPException(status_code=400, detail="Audiobook text cannot be empty.")

    total_chunks = sum(len(ch["chunks"]) for ch in chapters)
    chapter_summaries = [
        {
            "index": ch["index"],
            "title": ch["title"],
            "status": "pending",
            "audio_url": None,
            "duration_sec": 0.0,
            "chunks_total": len(ch["chunks"]),
            "chunks_done": 0,
        }
        for ch in chapters
    ]
    progress = {
        "completed_chunks": 0,
        "total_chunks": total_chunks,
        "percent": 0.0,
        "current_chapter": 1,
        "total_chapters": len(chapters),
        "current_chapter_title": chapters[0]["title"],
    }

    snippet = re.sub(r'\s+', ' ', podcast.text.strip())[:240]
    podcast_data = {
        "title": podcast.title,
        "engine": podcast.engine,
        "voice": podcast.voice,
        "lang": podcast.lang or "en",
        "description": snippet,
        "status": "queued",
        "audio_url": None,
        "chapters": chapter_summaries,
        "progress": progress,
        "created_at": time.time(),
    }
    success, podcast_id = user_manager.add_podcast(username, podcast_data)

    if not success or not podcast_id:
        raise HTTPException(status_code=404, detail="User not found or failed to add audiobook.")

    manifest = {
        "podcast_id": podcast_id,
        "title": podcast.title,
        "engine": podcast.engine,
        "voice": podcast.voice,
        "lang": podcast.lang or "en",
        "api_key": podcast.api_key,
        "hf_token": podcast.hf_token,
        "model": podcast.model,
        "chapters": chapters,
    }
    audiobook_worker.save_manifest(podcast_id, manifest)
    audiobook_worker.enqueue(username, podcast_id)

    return JSONResponse(content={
        "message": "Audiobook generation started.",
        "podcast_id": podcast_id,
        "status": "queued",
        "progress": progress,
        "chapters": chapter_summaries,
    })


@router.get("/api/users/{username}/podcasts/{podcast_id}/status")
async def get_podcast_status_route(username: str, podcast_id: str, request: Request):
    require_authorized_user(username, request)
    user_data = user_manager.get_user_data(username)
    podcasts = user_data.get("podcasts", {}) if user_data else {}
    podcast_data = podcasts.get(podcast_id)
    if not podcast_data:
        raise HTTPException(status_code=404, detail="Audiobook not found.")

    return {
        "id": podcast_id,
        "status": podcast_data.get("status", "unknown"),
        "progress": podcast_data.get("progress"),
        "chapters": podcast_data.get("chapters", []),
        "audio_url": podcast_data.get("audio_url"),
        "duration_sec": podcast_data.get("duration_sec"),
        "error": podcast_data.get("error"),
    }


@router.post("/api/users/{username}/podcasts/{podcast_id}/pause")
async def pause_podcast_route(username: str, podcast_id: str, request: Request):
    require_authorized_user(username, request)
    user_data = user_manager.get_user_data(username)
    podcasts = user_data.get("podcasts", {}) if user_data else {}
    podcast_data = podcasts.get(podcast_id)
    if not podcast_data:
        raise HTTPException(status_code=404, detail="Audiobook not found.")

    signaled = audiobook_worker.request_pause(username, podcast_id)
    if not signaled and podcast_data.get("status") in ("queued", "generating"):
        user_manager.update_podcast(username, podcast_id, {"status": "paused"})

    return {"message": "Audiobook pause requested.", "podcast_id": podcast_id}


@router.post("/api/users/{username}/podcasts/{podcast_id}/retry")
async def retry_podcast_route(username: str, podcast_id: str, request: Request):
    require_authorized_user(username, request)
    user_data = user_manager.get_user_data(username)
    podcasts = user_data.get("podcasts", {}) if user_data else {}
    podcast_data = podcasts.get(podcast_id)
    if not podcast_data:
        raise HTTPException(status_code=404, detail="Audiobook not found.")

    if audiobook_worker.is_job_active(username, podcast_id):
        return {"message": "Audiobook is already generating.", "podcast_id": podcast_id, "status": "generating"}

    manifest = audiobook_worker.load_manifest(podcast_id)
    if not manifest:
        legacy_text = (podcast_data.get("text") or "").strip()
        if not legacy_text:
            raise HTTPException(status_code=400, detail="Audiobook source text is unavailable for retry.")
        chapters = split_into_chapters(legacy_text)
        manifest = {
            "podcast_id": podcast_id,
            "title": podcast_data.get("title", "Audiobook"),
            "engine": podcast_data.get("engine", "piper"),
            "voice": podcast_data.get("voice", ""),
            "lang": podcast_data.get("lang", "en"),
            "api_key": podcast_data.get("api_key"),
            "hf_token": podcast_data.get("hf_token"),
            "model": podcast_data.get("model"),
            "chapters": chapters,
        }
        audiobook_worker.save_manifest(podcast_id, manifest)

    user_manager.update_podcast(username, podcast_id, {"status": "queued", "error": None})
    audiobook_worker.enqueue(username, podcast_id)
    return {"message": "Audiobook generation resumed.", "podcast_id": podcast_id, "status": "queued"}


@router.post("/api/users/{username}/podcasts/{podcast_id}/compress")
async def compress_podcast_route(username: str, podcast_id: str, request: Request):
    require_authorized_user(username, request)
    try:
        import asyncio
        result = await asyncio.to_thread(
            compress_podcast_audio, AUDIO_CACHE_DIR, user_manager, username, podcast_id
        )
        return {"message": "Audiobook compressed successfully.", **result}
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to compress audiobook: {e}")


@router.get("/api/users/{username}/podcasts/{podcast_id}/download")
async def download_podcast_route(username: str, podcast_id: str, request: Request):
    require_authorized_user(username, request)
    user_data = user_manager.get_user_data(username)
    podcast_data = (user_data or {}).get("podcasts", {}).get(podcast_id)
    if not podcast_data:
        raise HTTPException(status_code=404, detail="Audiobook not found.")

    safe_title = re.sub(r'[^a-zA-Z0-9_\-\s]', '', podcast_data.get("title", "audiobook")).strip() or "audiobook"
    chapters = [ch for ch in (podcast_data.get("chapters") or []) if ch.get("audio_url")]

    if len(chapters) <= 1:
        audio_url = chapters[0]["audio_url"] if chapters else podcast_data.get("audio_url")
        file_path = _safe_cache_path(AUDIO_CACHE_DIR, audio_url)
        if not file_path or not os.path.exists(file_path):
            raise HTTPException(status_code=404, detail="Audiobook audio file not found.")
        ext = os.path.splitext(file_path)[1] or ".mp3"
        media_type = "audio/mpeg" if ext.lower() == ".mp3" else "audio/wav"
        return FileResponse(file_path, media_type=media_type, filename=f"{safe_title}{ext}")

    zip_path = build_audiobook_zip(AUDIO_CACHE_DIR, podcast_id, podcast_data)
    return FileResponse(zip_path, media_type="application/zip", filename=f"{safe_title}.zip")


@router.api_route("/api/users/{username}/podcasts/{podcast_id}/progress", methods=["PATCH", "POST"])
async def update_podcast_progress_route(
    username: str,
    podcast_id: str,
    progress: PodcastProgressUpdate,
    request: Request,
):
    require_authorized_user(username, request)
    listening_progress = {
        "chapter_index": max(0, progress.chapter_index),
        "position_sec": max(0.0, progress.position_sec),
        "duration_sec": progress.duration_sec,
        "playback_rate": progress.playback_rate or 1.0,
        "completed": bool(progress.completed),
        "last_played_at": time.time(),
    }
    success = user_manager.update_podcast(username, podcast_id, {"listening_progress": listening_progress})
    if not success:
        raise HTTPException(status_code=404, detail="Audiobook not found.")
    return {"message": "Progress saved.", "listening_progress": listening_progress}


@router.get("/api/noise_files")
async def get_noise_files():
    """Get all noise audio files from /static/audio/noise"""
    noise_dir = os.path.join(STATIC_DIR, "audio", "noise")
    if not os.path.exists(noise_dir):
        return JSONResponse(content={"files": []})
    
    try:
        files = []
        for filename in os.listdir(noise_dir):
            if filename.lower().endswith(('.wav', '.mp3', '.ogg', '.flac')):
                files.append(filename)
        return JSONResponse(content={"files": files})
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to read noise files: {str(e)}")
