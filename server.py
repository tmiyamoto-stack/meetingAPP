"""
Meeting Minutes Web App
- Gemini API for transcription and structured meeting minutes generation
- FastAPI backend with password authentication
- Google Cloud Storage backed cache and learning-data archive
"""

import base64
import hashlib
import hmac
import json
import mimetypes
import os
import re
import subprocess
import tempfile
import time
import uuid
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from typing import Optional

from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from google.cloud import storage as gcs
import google.generativeai as genai
from google.generativeai.types import HarmBlockThreshold, HarmCategory

load_dotenv()

app = FastAPI()

genai.configure(api_key=os.getenv("GEMINI_API_KEY"))
model_flash = genai.GenerativeModel("gemini-2.5-flash")
model_pro = genai.GenerativeModel("gemini-2.5-pro")

GCS_BUCKET = os.getenv("GCS_BUCKET", "meeting-minutes-app-data")
AUTH_USER = os.getenv("AUTH_USER", "admin")
AUTH_PASS_HASH = os.getenv("AUTH_PASS_HASH", "")
SESSION_SECRET = os.getenv("SESSION_SECRET", hashlib.sha256(os.urandom(32)).hexdigest())
EDIT_THRESHOLD = float(os.getenv("EDIT_THRESHOLD", "0.60"))
EDIT_EVAL_COUNT = int(os.getenv("EDIT_EVAL_COUNT", "5"))
TRANSCRIPT_CACHE_PREFIX = os.getenv("TRANSCRIPT_CACHE_PREFIX", "transcript_cache")
MINUTES_CACHE_PREFIX = os.getenv("MINUTES_CACHE_PREFIX", "minutes_cache")
TRANSCRIPT_ARCHIVE_PREFIX = os.getenv("TRANSCRIPT_ARCHIVE_PREFIX", "transcripts")
LEARNING_PROGRESS_PREFIX = os.getenv("LEARNING_PROGRESS_PREFIX", "learning_progress")
SAVE_TRANSCRIPT_ARCHIVE = os.getenv("SAVE_TRANSCRIPT_ARCHIVE", "1") == "1"
LOCAL_SUMMARY_MAX_LINES = int(os.getenv("LOCAL_SUMMARY_MAX_LINES", "5"))
LOCAL_SUMMARY_MAX_CHARS = int(os.getenv("LOCAL_SUMMARY_MAX_CHARS", "280"))
MAX_INLINE_TRANSCRIBE_BYTES = int(os.getenv("MAX_INLINE_TRANSCRIBE_BYTES", "20971520"))
MAX_DIRECT_UPLOAD_FILE_BYTES = int(os.getenv("MAX_DIRECT_UPLOAD_FILE_BYTES", "31457280"))
MAX_CHUNKED_UPLOAD_FILE_BYTES = int(os.getenv("MAX_CHUNKED_UPLOAD_FILE_BYTES", "10737418240"))
UPLOAD_CHUNK_BYTES = int(os.getenv("UPLOAD_CHUNK_BYTES", "8388608"))
MAX_UPLOAD_CHUNK_BYTES = int(os.getenv("MAX_UPLOAD_CHUNK_BYTES", "12582912"))
UPLOAD_CHUNK_PREFIX = os.getenv("UPLOAD_CHUNK_PREFIX", "uploads/chunks")
UPLOAD_FINAL_PREFIX = os.getenv("UPLOAD_FINAL_PREFIX", "uploads/files")
DELETE_UPLOADED_AFTER_TRANSCRIBE = os.getenv("DELETE_UPLOADED_AFTER_TRANSCRIBE", "1") == "1"
ARCHIVE_AUDIO = os.getenv("ARCHIVE_AUDIO", "1") == "1"
AUDIO_ARCHIVE_PREFIX = os.getenv("AUDIO_ARCHIVE_PREFIX", "audio_archive")
TRANSCRIBE_SEGMENT_SECONDS = int(os.getenv("TRANSCRIBE_SEGMENT_SECONDS", "1800"))
FFMPEG_BINARY = os.getenv("FFMPEG_BINARY", "ffmpeg")

JST = timezone(timedelta(hours=9))
UPLOAD_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{8,100}$")
MINUTES_FIELDS = ["minutes", "key_points", "decisions", "todos", "homework"]

EXTENSION_MIME_MAP = {
    ".webm": "audio/webm",
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".m4a": "audio/mp4",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".aac": "audio/aac",
    ".flac": "audio/flac",
}

SAFETY_SETTINGS = {
    HarmCategory.HARM_CATEGORY_HARASSMENT: HarmBlockThreshold.BLOCK_NONE,
    HarmCategory.HARM_CATEGORY_HATE_SPEECH: HarmBlockThreshold.BLOCK_NONE,
    HarmCategory.HARM_CATEGORY_SEXUALLY_EXPLICIT: HarmBlockThreshold.BLOCK_NONE,
    HarmCategory.HARM_CATEGORY_DANGEROUS_CONTENT: HarmBlockThreshold.BLOCK_NONE,
}

TRANSCRIBE_PROMPT = (
    "以下の音声を正確に日本語で文字起こししてください。"
    "話者が複数いる場合は区別してください。"
    "音声がない場合や聞き取れない場合は空文字を返してください。"
    "文字起こしテキストのみを返してください。"
)

MINUTES_PROMPT = """\
あなたは日本語の会議、商談、1on1、面談、打ち合わせの議事録を作成するアシスタントです。
入力された文字起こしをもとに、内容を整理して実務で使いやすい記録を作成してください。

必ず次の JSON だけを返してください。各値は改行を含む文字列です。

{
  "minutes": "議事録本文",
  "key_points": "要点",
  "decisions": "決定事項。なければ「特になし」",
  "todos": "ToDo。なければ「特になし」",
  "homework": "次回までの宿題や持ち帰り事項。なければ「特になし」"
}

ルール:
- 文字起こしにない内容は創作しない
- 不明点は断定しない
- 議事録本文は時系列または論点ごとに整理する
- 要点、決定事項、ToDo、宿題は箇条書きを基本にする
- 事前メモがあれば文脈理解に使うが、事実の補完はしない
- JSON 以外は出力しない
"""


def get_gcs_bucket():
    client = gcs.Client()
    return client.bucket(GCS_BUCKET)


def calc_edit_ratio(original: dict, corrected: dict) -> float:
    original_text = "\n".join(original.get(k, "") for k in MINUTES_FIELDS)
    corrected_text = "\n".join(corrected.get(k, "") for k in MINUTES_FIELDS)
    if not original_text and not corrected_text:
        return 0.0
    similarity = SequenceMatcher(None, original_text, corrected_text).ratio()
    return 1.0 - similarity


def should_use_pro() -> bool:
    try:
        bucket = get_gcs_bucket()
        blobs = list(bucket.list_blobs(prefix="examples/"))
        blobs.sort(key=lambda b: b.name, reverse=True)
        if len(blobs) < 3:
            return False

        ratios = []
        for blob in blobs[:EDIT_EVAL_COUNT]:
            data = json.loads(blob.download_as_text())
            if "original_minutes" in data and "minutes_output" in data:
                ratios.append(calc_edit_ratio(data["original_minutes"], data["minutes_output"]))

        if not ratios:
            return False
        return (sum(ratios) / len(ratios)) > EDIT_THRESHOLD
    except Exception as e:
        print(f"モデル選択エラー: {e}")
        return False


def get_minutes_model():
    if should_use_pro():
        return model_pro, "gemini-2.5-pro"
    return model_flash, "gemini-2.5-flash"


def resolve_media_mime_from_values(
    content_type: Optional[str],
    filename: Optional[str],
    default_mime: str = "audio/webm",
) -> str:
    content_type = (content_type or "").split(";")[0].strip().lower()
    filename = (filename or "").strip()
    ext = os.path.splitext(filename.lower())[1]
    guessed_by_ext = EXTENSION_MIME_MAP.get(ext)
    guessed_by_stdlib = (mimetypes.guess_type(filename)[0] or "").lower()
    for candidate in (content_type, guessed_by_ext, guessed_by_stdlib):
        if candidate and candidate.startswith(("audio/", "video/")):
            return candidate
    return default_mime


def resolve_media_mime(upload: UploadFile, default_mime: str = "audio/webm") -> str:
    return resolve_media_mime_from_values(upload.content_type, upload.filename, default_mime)


def sanitize_upload_id(upload_id: str) -> str:
    if not UPLOAD_ID_RE.match(upload_id):
        raise HTTPException(status_code=400, detail="upload_id が不正です")
    return upload_id


def make_upload_id() -> str:
    return f"{datetime.now(JST).strftime('%Y%m%d%H%M%S')}_{uuid.uuid4().hex}"


def md5_base64_to_hex(md5_b64: str) -> str:
    try:
        return base64.b64decode(md5_b64).hex()
    except Exception:
        return ""


def transcript_cache_key_from_hash(sha256_hex: Optional[str], md5_b64: Optional[str], fallback: str) -> str:
    if sha256_hex:
        return f"sha256_{sha256_hex}"
    md5_hex = md5_base64_to_hex(md5_b64 or "")
    if md5_hex:
        return f"md5_{md5_hex}"
    return f"fallback_{hashlib.sha256(fallback.encode()).hexdigest()}"


def load_json_blob(bucket, blob_name: str) -> Optional[dict]:
    try:
        blob = bucket.blob(blob_name)
        if not blob.exists():
            return None
        return json.loads(blob.download_as_text())
    except Exception:
        return None


def save_json_blob(bucket, blob_name: str, payload: dict, source_tag: str):
    try:
        bucket.blob(blob_name).upload_from_string(
            json.dumps(payload, ensure_ascii=False),
            content_type="application/json",
        )
    except Exception as e:
        print(f"[{source_tag}] 保存失敗 blob={blob_name}: {e}")


def load_transcript_cache(bucket, cache_key: str) -> Optional[dict]:
    return load_json_blob(bucket, f"{TRANSCRIPT_CACHE_PREFIX}/{cache_key}.json")


def save_transcript_cache(bucket, cache_key: str, payload: dict):
    save_json_blob(bucket, f"{TRANSCRIPT_CACHE_PREFIX}/{cache_key}.json", payload, "TranscriptCache")


def load_minutes_cache(bucket, cache_key: str) -> Optional[dict]:
    return load_json_blob(bucket, f"{MINUTES_CACHE_PREFIX}/{cache_key}.json")


def save_minutes_cache(bucket, cache_key: str, payload: dict):
    save_json_blob(bucket, f"{MINUTES_CACHE_PREFIX}/{cache_key}.json", payload, "MinutesCache")


def build_minutes_cache_key(system_prompt: str, user_prompt: str, model_name: str) -> str:
    payload = "\n".join([model_name, system_prompt, user_prompt])
    return f"sha256_{hashlib.sha256(payload.encode()).hexdigest()}"


def summarize_transcript_local(transcript: str) -> str:
    text = (transcript or "").strip()
    if not text:
        return ""
    if "\n" not in text and "\\n" in text:
        text = text.replace("\\n", "\n")

    lines = []
    for raw in text.splitlines():
        line = re.sub(r"^話者\d+\s*[:：]\s*", "", raw.strip())
        if not line:
            continue
        lines.append(line)
        if len(lines) >= LOCAL_SUMMARY_MAX_LINES:
            break

    summary = " / ".join(lines) if lines else text
    if len(summary) > LOCAL_SUMMARY_MAX_CHARS:
        summary = summary[:LOCAL_SUMMARY_MAX_CHARS - 1] + "…"
    return summary


def classify_section_change(before: str, after: str, change_ratio: float) -> str:
    if before == after:
        return "unchanged"
    if not before and after:
        return "added"
    if before and not after:
        return "removed"
    if change_ratio <= 0.10:
        return "minor_edit"
    if change_ratio <= 0.40:
        return "edited"
    return "major_rewrite"


def build_minutes_diff(original: dict, corrected: dict) -> dict:
    sections = {}
    changed_sections = []
    for key in MINUTES_FIELDS:
        before = (original.get(key, "") or "").strip()
        after = (corrected.get(key, "") or "").strip()
        similarity = SequenceMatcher(None, before, after).ratio() if (before or after) else 1.0
        change_ratio = round(1.0 - similarity, 3)
        change_type = classify_section_change(before, after, change_ratio)
        if change_type != "unchanged":
            changed_sections.append(key)
        sections[key] = {
            "change_type": change_type,
            "change_ratio": change_ratio,
            "before_chars": len(before),
            "after_chars": len(after),
        }
    return {
        "changed_sections": changed_sections,
        "changed_section_count": len(changed_sections),
        "sections": sections,
    }


def build_modified_sections(original: dict, corrected: dict) -> dict:
    modified = {}
    for key in MINUTES_FIELDS:
        before = (original.get(key, "") or "").strip()
        after = (corrected.get(key, "") or "").strip()
        if before == after:
            continue
        modified[key] = {
            "before": before,
            "after": after,
            "before_chars": len(before),
            "after_chars": len(after),
        }
    return modified


def save_transcript_archive(bucket, transcript: str, transcript_hash: str) -> Optional[str]:
    if not SAVE_TRANSCRIPT_ARCHIVE:
        return None
    try:
        blob_name = f"{TRANSCRIPT_ARCHIVE_PREFIX}/{transcript_hash}.txt"
        blob = bucket.blob(blob_name)
        if not blob.exists():
            blob.upload_from_string(transcript, content_type="text/plain; charset=utf-8")
        return blob_name
    except Exception as e:
        print(f"[TranscriptArchive] 保存失敗 hash={transcript_hash}: {e}")
        return None


def save_learning_progress(bucket, transcript_hash: str, payload: dict) -> Optional[str]:
    if not transcript_hash:
        return None
    try:
        stamp = datetime.now(JST).strftime("%Y%m%d_%H%M%S_%f")
        blob_name = f"{LEARNING_PROGRESS_PREFIX}/{transcript_hash}/{stamp}_{uuid.uuid4().hex[:8]}.json"
        bucket.blob(blob_name).upload_from_string(
            json.dumps(payload, ensure_ascii=False, indent=2),
            content_type="application/json",
        )
        return blob_name
    except Exception as e:
        print(f"[LearningProgress] 保存失敗 hash={transcript_hash}: {e}")
        return None


def archive_audio_object(bucket, src_blob_name: str, filename: str, transcript_hash: Optional[str]) -> Optional[str]:
    if not ARCHIVE_AUDIO:
        return None
    try:
        ext = os.path.splitext(filename or src_blob_name)[1] or ".bin"
        stamp = datetime.now(JST).strftime("%Y%m%d_%H%M%S")
        suffix = transcript_hash[:16] if transcript_hash else uuid.uuid4().hex[:16]
        dst_name = f"{AUDIO_ARCHIVE_PREFIX}/{stamp}_{suffix}{ext}"
        bucket.copy_blob(bucket.blob(src_blob_name), bucket, dst_name)
        return dst_name
    except Exception as e:
        print(f"[AudioArchive] コピー失敗 src={src_blob_name}: {e}")
        return None


def archive_audio_from_path(bucket, local_path: str, filename: str, content_type: str, transcript_hash: Optional[str]) -> Optional[str]:
    if not ARCHIVE_AUDIO:
        return None
    try:
        ext = os.path.splitext(filename or local_path)[1] or ".bin"
        stamp = datetime.now(JST).strftime("%Y%m%d_%H%M%S")
        suffix = transcript_hash[:16] if transcript_hash else uuid.uuid4().hex[:16]
        dst_name = f"{AUDIO_ARCHIVE_PREFIX}/{stamp}_{suffix}{ext}"
        bucket.blob(dst_name).upload_from_filename(local_path, content_type=content_type or "application/octet-stream")
        return dst_name
    except Exception as e:
        print(f"[AudioArchive] アップロード失敗 path={local_path}: {e}")
        return None


def sha256_file(path: str, chunk_size: int = 1024 * 1024) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            block = f.read(chunk_size)
            if not block:
                break
            h.update(block)
    return h.hexdigest()


def compose_blob_names(bucket, source_names: list[str], destination_name: str, temp_prefix: str) -> list[str]:
    if not source_names:
        raise HTTPException(status_code=400, detail="結合対象がありません")
    current = source_names[:]
    created_temp = []
    round_index = 0
    while len(current) > 32:
        next_round = []
        for i in range(0, len(current), 32):
            group = current[i:i + 32]
            temp_name = f"{temp_prefix}/r{round_index}_{i // 32:04d}"
            bucket.blob(temp_name).compose([bucket.blob(name) for name in group])
            next_round.append(temp_name)
            created_temp.append(temp_name)
        current = next_round
        round_index += 1
    bucket.blob(destination_name).compose([bucket.blob(name) for name in current])
    return created_temp


def get_file_state_name(file_obj) -> str:
    state = getattr(file_obj, "state", None)
    if state is None:
        return ""
    return getattr(state, "name", str(state))


def transcribe_with_file_api(local_path: str, mime_type: str) -> str:
    uploaded_name = None
    try:
        uploaded = genai.upload_file(path=local_path, mime_type=mime_type)
        uploaded_name = getattr(uploaded, "name", None)
        while get_file_state_name(uploaded) == "PROCESSING":
            time.sleep(2)
            uploaded = genai.get_file(uploaded_name)
        if get_file_state_name(uploaded) == "FAILED":
            raise RuntimeError(f"Geminiファイル処理に失敗しました: {uploaded.state}")

        response = model_flash.generate_content(
            [TRANSCRIBE_PROMPT, uploaded],
            generation_config=genai.GenerationConfig(temperature=0.1, max_output_tokens=8192),
            safety_settings=SAFETY_SETTINGS,
        )
        if not response.parts:
            return ""
        return response.text.strip()
    finally:
        if uploaded_name:
            try:
                genai.delete_file(uploaded_name)
            except Exception:
                pass


def split_media_for_transcription(local_path: str) -> list[str]:
    temp_dir = tempfile.mkdtemp(prefix="minutes_segments_")
    segment_pattern = os.path.join(temp_dir, "segment_%04d.mp3")
    cmd = [
        FFMPEG_BINARY,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        local_path,
        "-vn",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-c:a",
        "libmp3lame",
        "-b:a",
        "64k",
        "-f",
        "segment",
        "-segment_time",
        str(TRANSCRIBE_SEGMENT_SECONDS),
        "-reset_timestamps",
        "1",
        segment_pattern,
    ]
    subprocess.run(cmd, check=True)
    segments = sorted(
        os.path.join(temp_dir, name)
        for name in os.listdir(temp_dir)
        if name.endswith(".mp3")
    )
    if not segments:
        raise RuntimeError("音声セグメントの生成に失敗しました")
    return segments


def transcribe_long_media(local_path: str) -> str:
    segments = split_media_for_transcription(local_path)
    try:
        texts = []
        total = len(segments)
        for index, segment_path in enumerate(segments, 1):
            print(f"[LongTranscribe] segment {index}/{total}: {os.path.basename(segment_path)}")
            text = transcribe_with_file_api(segment_path, "audio/mp3").strip()
            if text:
                texts.append(text)
        return "\n".join(texts).strip()
    finally:
        for segment_path in segments:
            try:
                os.remove(segment_path)
            except Exception:
                pass
        segment_dir = os.path.dirname(segments[0]) if segments else None
        if segment_dir and os.path.isdir(segment_dir):
            try:
                os.rmdir(segment_dir)
            except Exception:
                pass


def transcribe_blob_with_cache(bucket, blob, filename_hint: str, content_type_hint: str, source_tag: str):
    blob.reload()
    size = int(blob.size or 0)
    fallback_key_seed = f"{filename_hint or blob.name}:{size}"
    md5_cache_key = None
    if blob.md5_hash:
        md5_cache_key = transcript_cache_key_from_hash(None, blob.md5_hash, fallback_key_seed)
        cached = load_transcript_cache(bucket, md5_cache_key)
        if cached is not None and isinstance(cached.get("text"), str):
            return cached["text"], True

    suffix = os.path.splitext((filename_hint or blob.name))[1] or ".bin"
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
            tmp_path = tmp.name
        blob.download_to_filename(tmp_path)

        sha256_hex = sha256_file(tmp_path)
        cache_key = transcript_cache_key_from_hash(sha256_hex, blob.md5_hash, fallback_key_seed)
        if cache_key != md5_cache_key:
            cached = load_transcript_cache(bucket, cache_key)
            if cached is not None and isinstance(cached.get("text"), str):
                return cached["text"], True

        mime_type = resolve_media_mime_from_values(content_type_hint or blob.content_type, filename_hint or blob.name, "video/mp4")
        text = transcribe_long_media(tmp_path)
        save_transcript_cache(
            bucket,
            cache_key,
            {
                "text": text,
                "created_at": datetime.now(JST).isoformat(),
                "source": source_tag,
                "size": size,
                "mime_type": mime_type,
                "object_name": blob.name,
                "sha256": sha256_hex,
            },
        )
        return text, False
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass


def create_session_token(user: str) -> str:
    expires = int(time.time()) + 86400 * 7
    payload = f"{user}:{expires}"
    sig = hmac.new(SESSION_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(f"{payload}:{sig}".encode()).decode()


def verify_session_token(token: str) -> Optional[str]:
    try:
        decoded = base64.urlsafe_b64decode(token.encode()).decode()
        user, expires_str, sig = decoded.rsplit(":", 2)
        expected_sig = hmac.new(
            SESSION_SECRET.encode(),
            f"{user}:{expires_str}".encode(),
            hashlib.sha256,
        ).hexdigest()
        if not hmac.compare_digest(sig, expected_sig):
            return None
        if int(expires_str) < int(time.time()):
            return None
        return user
    except Exception:
        return None


def require_auth(request: Request):
    token = request.cookies.get("session")
    if not token:
        raise HTTPException(status_code=401, detail="認証が必要です")
    user = verify_session_token(token)
    if not user:
        raise HTTPException(status_code=401, detail="セッションが無効です。再ログインしてください。")
    return user


def load_examples(max_examples: int = 3):
    try:
        bucket = get_gcs_bucket()
        blobs = list(bucket.list_blobs(prefix="examples/"))
        blobs.sort(key=lambda b: b.name, reverse=True)
        return [json.loads(blob.download_as_text()) for blob in blobs[:max_examples]]
    except Exception as e:
        print(f"学習データ読み込みエラー: {e}")
        return []


def build_examples_prompt(examples: list[dict]) -> str:
    if not examples:
        return ""
    parts = ["\n\n## 過去の議事録例（表現の参考）\n"]
    for i, ex in enumerate(examples, 1):
        parts.append(f"### 例{i}")
        parts.append(f"文字起こしの要約: {ex.get('transcript_summary', '(なし)')}")
        parts.append(f"```json\n{json.dumps(ex.get('minutes_output', {}), ensure_ascii=False, indent=2)}\n```")
    return "\n".join(parts)


def extract_json(text: str) -> dict:
    text = text.strip()
    if "```json" in text:
        text = text.split("```json", 1)[1].split("```", 1)[0].strip()
    elif "```" in text:
        text = text.split("```", 1)[1].split("```", 1)[0].strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start >= 0 and end > start:
            return json.loads(text[start:end + 1])
        raise


def normalize_minutes_output(payload: dict) -> dict:
    normalized = {}
    for key in MINUTES_FIELDS:
        value = payload.get(key, "")
        normalized[key] = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return normalized


def build_minutes_user_prompt(transcript: str, context: str) -> str:
    parts = []
    if context.strip():
        parts.append(f"## 事前メモ\n{context.strip()}")
    parts.append(f"## 文字起こし\n{transcript.strip()}")
    return "\n\n".join(parts)


@app.post("/auth/login")
async def auth_login(request: Request):
    body = await request.json()
    user = body.get("user", "")
    password = body.get("password", "")
    pass_hash = hashlib.sha256(password.encode()).hexdigest()
    if user != AUTH_USER or pass_hash != AUTH_PASS_HASH:
        raise HTTPException(status_code=401, detail="IDまたはパスワードが違います")
    response = JSONResponse({"status": "ok", "user": user})
    response.set_cookie(
        key="session",
        value=create_session_token(user),
        httponly=True,
        secure=True,
        samesite="strict",
        max_age=86400 * 7,
    )
    return response


@app.post("/auth/logout")
async def logout():
    response = JSONResponse({"status": "ok"})
    response.delete_cookie("session")
    return response


@app.get("/auth/me")
async def auth_me(request: Request):
    token = request.cookies.get("session")
    if not token:
        return JSONResponse({"authenticated": False})
    user = verify_session_token(token)
    return JSONResponse({"authenticated": bool(user), "user": user or ""})


@app.post("/transcribe")
async def transcribe(
    request: Request,
    audio: UploadFile = File(...),
    input_mode: Optional[str] = Form(None),
    display_surface: Optional[str] = Form(None),
    system_track_label: Optional[str] = Form(None),
    max_system_level: Optional[float] = Form(None),
    max_mic_level: Optional[float] = Form(None),
    level_samples: Optional[int] = Form(None),
):
    require_auth(request)
    filename = audio.filename or "(unknown)"
    content_type = audio.content_type or "(unknown)"
    mime_type = "audio/webm"
    content_size = 0
    try:
        content = await audio.read()
        content_size = len(content)
        if not content:
            raise HTTPException(status_code=400, detail="音声データが空です")
        if content_size > MAX_INLINE_TRANSCRIBE_BYTES:
            raise HTTPException(status_code=413, detail="音声チャンクが大きすぎます")
        mime_type = resolve_media_mime(audio, default_mime="audio/webm")
        print(
            f"[Transcribe] filename={filename} type={content_type} mime={mime_type} bytes={content_size} "
            f"mode={input_mode or '-'} surface={display_surface or '-'} track={system_track_label or '-'} "
            f"max_system={max_system_level if max_system_level is not None else '-'} "
            f"max_mic={max_mic_level if max_mic_level is not None else '-'} "
            f"samples={level_samples if level_samples is not None else '-'}"
        )
        response = model_flash.generate_content(
            [TRANSCRIBE_PROMPT, {"mime_type": mime_type, "data": base64.b64encode(content).decode("utf-8")}],
            generation_config=genai.GenerationConfig(temperature=0.1, max_output_tokens=4096),
            safety_settings=SAFETY_SETTINGS,
        )
        if not response.parts:
            return {"text": ""}
        return {"text": response.text.strip()}
    except HTTPException:
        raise
    except Exception as e:
        print(f"[Transcribe] エラー {filename} {content_type} {content_size}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/upload-init")
async def upload_init(
    request: Request,
    filename: str = Form(...),
    content_type: str = Form("application/octet-stream"),
    size: int = Form(...),
):
    require_auth(request)
    if size <= 0:
        raise HTTPException(status_code=400, detail="ファイルサイズが不正です")
    if size > MAX_CHUNKED_UPLOAD_FILE_BYTES:
        raise HTTPException(status_code=413, detail="ファイルサイズが大きすぎます")

    upload_id = make_upload_id()
    total_chunks = (size + UPLOAD_CHUNK_BYTES - 1) // UPLOAD_CHUNK_BYTES
    print(f"[UploadInit] {upload_id} {filename} {content_type} {size} {total_chunks}")
    return JSONResponse({
        "upload_id": upload_id,
        "chunk_size": UPLOAD_CHUNK_BYTES,
        "total_chunks": total_chunks,
        "max_size_mb": round(MAX_CHUNKED_UPLOAD_FILE_BYTES / 1024 / 1024),
    })


@app.post("/upload-chunk")
async def upload_chunk(
    request: Request,
    upload_id: str = Form(...),
    chunk_index: int = Form(...),
    total_chunks: int = Form(...),
    chunk: UploadFile = File(...),
):
    require_auth(request)
    upload_id = sanitize_upload_id(upload_id)
    if total_chunks <= 0 or chunk_index < 0 or chunk_index >= total_chunks:
        raise HTTPException(status_code=400, detail="chunk パラメータが不正です")

    content = await chunk.read()
    chunk_size = len(content)
    if chunk_size <= 0:
        raise HTTPException(status_code=400, detail="チャンクが空です")
    if chunk_size > MAX_UPLOAD_CHUNK_BYTES:
        raise HTTPException(status_code=413, detail="チャンクが大きすぎます")

    bucket = get_gcs_bucket()
    chunk_name = f"{UPLOAD_CHUNK_PREFIX}/{upload_id}/{chunk_index:06d}.part"
    bucket.blob(chunk_name).upload_from_string(content, content_type="application/octet-stream")
    return JSONResponse({"status": "ok", "chunk_index": chunk_index})


@app.post("/upload-complete")
async def upload_complete(
    request: Request,
    upload_id: str = Form(...),
    total_chunks: int = Form(...),
    filename: str = Form(...),
    content_type: str = Form("application/octet-stream"),
):
    require_auth(request)
    upload_id = sanitize_upload_id(upload_id)
    if total_chunks <= 0:
        raise HTTPException(status_code=400, detail="total_chunks が不正です")

    bucket = get_gcs_bucket()
    chunk_names = [f"{UPLOAD_CHUNK_PREFIX}/{upload_id}/{i:06d}.part" for i in range(total_chunks)]
    missing = [name for name in chunk_names if not bucket.blob(name).exists()]
    if missing:
        raise HTTPException(status_code=400, detail=f"未アップロードのチャンクがあります（不足: {len(missing)}件）")

    ext = os.path.splitext(filename)[1] or ".bin"
    final_object_name = f"{UPLOAD_FINAL_PREFIX}/{upload_id}{ext}"
    temp_compose_prefix = f"{UPLOAD_FINAL_PREFIX}/_compose/{upload_id}"
    temp_created = []
    try:
        temp_created = compose_blob_names(bucket, chunk_names, final_object_name, temp_compose_prefix)
        final_blob = bucket.blob(final_object_name)
        final_blob.reload()
        if int(final_blob.size or 0) > MAX_CHUNKED_UPLOAD_FILE_BYTES:
            raise HTTPException(status_code=413, detail="ファイルサイズが大きすぎます")

        text, cached = transcribe_blob_with_cache(bucket, final_blob, filename, content_type, "UploadComplete")
        transcript_hash = hashlib.sha256(text.encode("utf-8")).hexdigest() if text else None
        archived_audio = archive_audio_object(bucket, final_object_name, filename, transcript_hash)
        return JSONResponse({"text": text, "cached": cached, "audio_archive": archived_audio})
    finally:
        for name in chunk_names + temp_created:
            try:
                bucket.blob(name).delete()
            except Exception:
                pass
        if DELETE_UPLOADED_AFTER_TRANSCRIBE:
            try:
                bucket.blob(final_object_name).delete()
            except Exception:
                pass


@app.post("/transcribe-file")
async def transcribe_file(request: Request, file: UploadFile = File(...)):
    require_auth(request)
    filename = file.filename or "(unknown)"
    content_type = file.content_type or "(unknown)"
    mime_type = "video/mp4"
    content_size = 0
    tmp_path = None
    try:
        content = await file.read()
        content_size = len(content)
        if not content:
            raise HTTPException(status_code=400, detail="アップロードファイルが空です")
        if content_size > MAX_DIRECT_UPLOAD_FILE_BYTES:
            raise HTTPException(status_code=413, detail="ファイルサイズが大きすぎます")

        cache_key = transcript_cache_key_from_hash(hashlib.sha256(content).hexdigest(), None, filename)
        bucket = get_gcs_bucket()
        cached = load_transcript_cache(bucket, cache_key)
        if cached is not None and isinstance(cached.get("text"), str):
            return {"text": cached["text"], "cached": True}

        mime_type = resolve_media_mime(file, default_mime="video/mp4")
        suffix = os.path.splitext(filename)[1] or ".bin"
        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
            tmp.write(content)
            tmp_path = tmp.name

        text = transcribe_long_media(tmp_path)
        save_transcript_cache(
            bucket,
            cache_key,
            {
                "text": text,
                "created_at": datetime.now(JST).isoformat(),
                "source": "TranscribeFile",
                "size": content_size,
                "mime_type": mime_type,
                "filename": filename,
            },
        )
        transcript_hash = hashlib.sha256(text.encode("utf-8")).hexdigest() if text else None
        archived_audio = archive_audio_from_path(bucket, tmp_path, filename, mime_type, transcript_hash)
        return {"text": text, "cached": False, "audio_archive": archived_audio}
    except HTTPException:
        raise
    except Exception as e:
        print(f"[TranscribeFile] エラー {filename} {content_type} {content_size}: {e}")
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass


@app.post("/generate-minutes")
async def generate_minutes(
    request: Request,
    transcript: str = Form(...),
    context: str = Form(""),
):
    require_auth(request)
    try:
        bucket = get_gcs_bucket()
        examples_prompt = build_examples_prompt(load_examples(max_examples=3))
        model, model_name = get_minutes_model()
        system_prompt = MINUTES_PROMPT + examples_prompt
        user_prompt = build_minutes_user_prompt(transcript, context)
        cache_key = build_minutes_cache_key(system_prompt, user_prompt, model_name)

        cached = load_minutes_cache(bucket, cache_key)
        if cached and all(k in cached for k in MINUTES_FIELDS):
            cached["cached"] = True
            return JSONResponse(cached)

        response = model.generate_content(
            [system_prompt, user_prompt],
            generation_config=genai.GenerationConfig(
                temperature=0.3,
                max_output_tokens=12288,
                response_mime_type="application/json",
            ),
            safety_settings=SAFETY_SETTINGS,
        )
        if not response.parts:
            return JSONResponse({**{key: "" for key in MINUTES_FIELDS}, "raw": True})

        text = response.text.strip()
        minutes_output = normalize_minutes_output(extract_json(text))
        minutes_output["_model"] = model_name
        minutes_output["cached"] = False

        save_minutes_cache(
            bucket,
            cache_key,
            {
                **minutes_output,
                "_model": model_name,
                "created_at": datetime.now(JST).isoformat(),
                "transcript_hash": hashlib.sha256(transcript.encode("utf-8")).hexdigest(),
                "context_hash": hashlib.sha256(context.encode("utf-8")).hexdigest(),
            },
        )
        return JSONResponse(minutes_output)
    except json.JSONDecodeError:
        raw_text = text if "text" in locals() else ""
        return JSONResponse({
            "minutes": raw_text,
            "key_points": "",
            "decisions": "",
            "todos": "",
            "homework": "",
            "raw": True,
        })
    except HTTPException:
        raise
    except Exception as e:
        print(f"[GenerateMinutes] エラー: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/save-example")
async def save_example(
    request: Request,
    transcript: str = Form(...),
    minutes: str = Form(...),
    key_points: str = Form(...),
    decisions: str = Form(...),
    todos: str = Form(...),
    homework: str = Form(...),
    original_minutes: str = Form(""),
    original_key_points: str = Form(""),
    original_decisions: str = Form(""),
    original_todos: str = Form(""),
    original_homework: str = Form(""),
    context: str = Form(""),
):
    require_auth(request)
    try:
        corrected_output = {
            "minutes": minutes,
            "key_points": key_points,
            "decisions": decisions,
            "todos": todos,
            "homework": homework,
        }
        original_output = {
            "minutes": original_minutes,
            "key_points": original_key_points,
            "decisions": original_decisions,
            "todos": original_todos,
            "homework": original_homework,
        }

        edit_ratio = calc_edit_ratio(original_output, corrected_output)
        output_diff = build_minutes_diff(original_output, corrected_output)
        modified_sections = build_modified_sections(original_output, corrected_output)

        transcript = transcript.strip()
        context = context.strip()
        transcript_hash = hashlib.sha256(transcript.encode("utf-8")).hexdigest() if transcript else ""
        context_hash = hashlib.sha256(context.encode("utf-8")).hexdigest() if context else ""
        transcript_summary = summarize_transcript_local(transcript)
        saved_at = datetime.now(JST).isoformat()

        bucket = get_gcs_bucket()
        transcript_blob = save_transcript_archive(bucket, transcript, transcript_hash) if transcript_hash else None
        progress_blob = save_learning_progress(
            bucket,
            transcript_hash,
            {
                "saved_at": saved_at,
                "transcript_hash": transcript_hash,
                "transcript_summary": transcript_summary,
                "transcript_chars": len(transcript),
                "transcript_blob": transcript_blob,
                "context": context,
                "context_hash": context_hash,
                "original_minutes": original_output,
                "minutes_output": corrected_output,
                "minutes_diff": output_diff,
                "modified_sections": modified_sections,
                "edit_ratio": round(edit_ratio, 3),
            },
        )

        example = {
            "transcript_summary": transcript_summary,
            "transcript_hash": transcript_hash,
            "transcript_chars": len(transcript),
            "transcript_blob": transcript_blob,
            "context": context,
            "context_hash": context_hash,
            "minutes_output": corrected_output,
            "original_minutes": original_output,
            "minutes_diff": output_diff,
            "modified_sections": modified_sections,
            "progress_blob": progress_blob,
            "edit_ratio": round(edit_ratio, 3),
            "saved_at": saved_at,
        }

        timestamp = datetime.now(JST).strftime("%Y%m%d_%H%M%S")
        bucket.blob(f"examples/{timestamp}.json").upload_from_string(
            json.dumps(example, ensure_ascii=False, indent=2),
            content_type="application/json",
        )
        return {"status": "ok", "message": "学習データとして保存しました", "edit_ratio": round(edit_ratio, 3)}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/examples/count")
async def examples_count(request: Request):
    require_auth(request)
    try:
        bucket = get_gcs_bucket()
        return {"count": sum(1 for _ in bucket.list_blobs(prefix="examples/"))}
    except Exception:
        return {"count": 0}


app.mount("/", StaticFiles(directory="static", html=True), name="static")


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", "8080"))
    uvicorn.run(app, host="0.0.0.0", port=port)
