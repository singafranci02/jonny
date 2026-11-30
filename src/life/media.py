"""What he sends Jarvis on Telegram besides text: voice notes, photos, files.

- Voice notes are transcribed on the Mac (faster-whisper, the model the
  voice mode uses) and then handled exactly as if he had typed them.
- Photos and files are saved in his Jarvis folder first (Inbox/Telegram/).
  A vision model describes a photo (what it is, and every bit of text on
  it); a file's text is read (PDF, Word, Excel, slides, plain text). Jarvis
  gets that as the message, with his caption, and acts on it.

The service (service.py) does the Telegram side; this module has no I/O
beyond the folder and the transcriber.
"""

from __future__ import annotations

import re
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path

from ..tools.documents import document_text, is_text

MAX_BYTES = 20 * 1024 * 1024  # what the Bot API lets a bot download
IMAGE_TYPES = {"image/jpeg", "image/png", "image/gif", "image/webp"}  # what the vision model reads as-is
IMAGE_MAX = 4_500_000  # bytes; bigger ones are shrunk first
TEXT_SHOWN = 6000  # characters of a file's text that come with the message
DESCRIBE = (
    "Describe this image for an assistant who can't see it, so it can act on it. Say what it is (receipt, "
    "letter, bill, ticket, screenshot, whiteboard, meal, label, place...). Then copy every piece of text that "
    "matters exactly as written: amounts, dates, times, names, addresses, reference numbers. Then anything "
    "actionable (a due date, an amount owed, a booking). Plain text, no preamble."
)
VOICE_KEYS = ("voice", "audio", "video_note")


def kind(msg: dict) -> str | None:
    """"voice", "photo", "file", or None for anything else (stickers, polls...)."""
    if any(msg.get(k) for k in VOICE_KEYS):
        return "voice"
    if msg.get("photo"):
        return "photo"
    doc = msg.get("document")
    if doc:
        return "photo" if str(doc.get("mime_type") or "").startswith("image/") else "file"
    return None


def attachment(msg: dict) -> dict:
    """The Telegram file object to download (the largest size of a photo)."""
    for k in VOICE_KEYS:
        if msg.get(k):
            return msg[k]
    if msg.get("photo"):
        return msg["photo"][-1]
    return msg.get("document") or {}


def file_name(msg: dict, now: datetime) -> str:
    doc = msg.get("document") or {}
    name = doc.get("file_name") or ("photo.jpg" if msg.get("photo") else "file")
    name = re.sub(r"[/\\:\0]", "-", name).strip(". ") or "file"
    return f"{now:%Y-%m-%d %H%M} {name}"


def save(folder: Path, name: str, data: bytes) -> Path:
    """Write the file into the folder; a name already taken gets " (2)"."""
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    n = 2
    while path.exists():
        path = folder / f"{Path(name).stem} ({n}){Path(name).suffix}"
        n += 1
    path.write_bytes(data)
    return path


def prepare_image(data: bytes, mime: str) -> tuple[bytes, str] | None:
    """Bytes the vision model can take: JPEG, PNG, GIF or WebP under ~4.5 MB.
    Anything else (an iPhone HEIC, a huge original) goes through macOS's own
    sips to a 2000-pixel JPEG. None when that isn't possible."""
    if mime in IMAGE_TYPES and len(data) <= IMAGE_MAX:
        return data, mime
    try:
        with tempfile.TemporaryDirectory() as tmp:
            src, out = Path(tmp) / "in", Path(tmp) / "out.jpg"
            src.write_bytes(data)
            subprocess.run(["/usr/bin/sips", "-s", "format", "jpeg", "-Z", "2000", str(src), "--out", str(out)],
                           check=True, capture_output=True, timeout=60)
            jpg = out.read_bytes()
    except (OSError, subprocess.SubprocessError):
        return None
    return (jpg, "image/jpeg") if len(jpg) <= IMAGE_MAX else None


def photo_message(caption: str, where: str, description: str | None) -> str:
    seen = description.strip() if description else "(I couldn't read the image)"
    head = f"{caption.strip()}\n\n" if caption.strip() else ""
    return f"{head}[He sent a photo, saved as {where}. What it shows: {seen}]"


def file_message(caption: str, where: str, name: str, data: bytes) -> str:
    text = document_text(name, data)
    head = f"{caption.strip()}\n\n" if caption.strip() else ""
    size = f"{max(1, len(data) // 1024)} KB"
    if not is_text(text) or not text.strip():
        return f"{head}[He sent a file, saved as {where} ({size}); its text can't be read here.]"
    more = f" Showing the first {TEXT_SHOWN} of {len(text)} characters; ws_read_file reads the rest." \
        if len(text) > TEXT_SHOWN else ""
    return f"{head}[He sent a file, saved as {where} ({size}).{more} Its text:\n{text[:TEXT_SHOWN]}]"


class Transcriber:
    """Voice notes to text with faster-whisper, loaded on first use (the
    server hands its own already-loaded model in instead; see server.py)."""

    def __init__(self, cfg: dict):
        self.cfg = cfg.get("stt", {}) or {}
        self._model = None

    def __call__(self, data: bytes) -> str:
        import io

        if self._model is None:
            from faster_whisper import WhisperModel

            self._model = WhisperModel(self.cfg.get("web_model") or self.cfg.get("model", "small.en"),
                                       device=self.cfg.get("device", "cpu"),
                                       compute_type=self.cfg.get("compute_type", "int8"))
        segments, _ = self._model.transcribe(io.BytesIO(data), language=self.cfg.get("language") or None,
                                             beam_size=self.cfg.get("beam_size", 5),
                                             condition_on_previous_text=False, vad_filter=True)
        return " ".join(s.text.strip() for s in segments).strip()
