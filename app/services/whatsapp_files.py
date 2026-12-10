"""WA outgoing media using the existing durable file table and guarded download.

TelegramFile is a historical table name. WA keys have their own prefix and
validation; Telegram/MAX behavior and schema remain unchanged.
"""
from datetime import datetime
import logging
import re
import uuid

from app.models import TelegramFile
from app.services import telegram, telegram_files
from app.services import whatsapp as wa
from app.services.file_cache import make_signed_url

MAX_BYTES = telegram_files.MAX_BYTES  # Local bound, not a verified edna limit.
logger = logging.getLogger(__name__)


def inspect_file(content, mime, name):
    if not isinstance(content, bytes) or not content or len(content) > MAX_BYTES:
        raise wa.WhatsAppError("media_empty_or_too_large")
    if not isinstance(name, str) or not name or len(name) > 255 or re.search(r'[\x00-\x1f\x7f/\\<>]', name):
        raise wa.WhatsAppError("media_invalid_name")
    mime = telegram_files.normalize_mime(mime)
    extension = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if extension == "mp4":
        # Check the ISO BMFF file type box; codec support still needs a device
        # test. Do not turn arbitrary bytes into VIDEO based on MIME alone.
        size = int.from_bytes(content[:4], "big")
        valid = (content[4:8] == b"ftyp" and 16 <= size <= min(len(content), 4096)
                 and size % 4 == 0)
        brands = {content[8:12], *(content[i:i + 4] for i in range(16, min(size, 4096), 4))} if valid else set()
        if not brands.intersection({b"isom", b"iso2", b"mp41", b"mp42", b"avc1", b"M4V "}):
            raise wa.WhatsAppError("media_type_mismatch")
        if mime not in {"video/mp4", "application/octet-stream"}:
            raise wa.WhatsAppError("media_type_mismatch")
        return "VIDEO", "video/mp4", "mp4"
    try:
        return telegram_files.inspect_file(content, mime, name)
    except telegram.TelegramError as exc:
        raise wa.WhatsAppError(exc.code, retryable=exc.retryable) from None


async def download(url, allowed_hosts):
    # Reuse the bounded HTTPS downloader: trusted portal host, public pinned IP,
    # redirect checks, TLS verification, no credentials forwarded to other hosts.
    try:
        return await telegram_files.download(url, allowed_hosts)
    except telegram.TelegramError as exc:
        raise wa.WhatsAppError(exc.code, retryable=exc.retryable) from None


def store(db, message, content, mime, name):
    media_type, mime, extension = inspect_file(content, mime, name)
    now = datetime.utcnow()
    key = "wa-%s.%s" % (uuid.uuid4().hex, extension)
    db.add(TelegramFile(key=key, message_id=message.id, content=content, content_type=mime,
                        name=name, expires_at=now + telegram_files.RETENTION))
    logger.info("WhatsApp outgoing file stored: channel=%s message_id=%s type=%s bytes=%s mime=%s",
                message.channel_id, message.id, media_type, len(content), mime)
    return key, media_type


def get(db, key, message_id=None):
    if not isinstance(key, str) or not key.startswith("wa-"):
        raise wa.WhatsAppError("media_file_unavailable")
    entry = db.get(TelegramFile, key)
    if entry is None or entry.expires_at <= datetime.utcnow() or (message_id is not None and entry.message_id != message_id):
        raise wa.WhatsAppError("media_file_unavailable")
    return entry


def outgoing_content(db, key, message):
    entry = get(db, key, message.id)
    if message.content_type not in {"IMAGE", "VIDEO", "DOCUMENT"}:
        raise wa.WhatsAppError("media_type_not_supported")
    content = {"type": message.content_type, "url": make_signed_url(key)}
    if message.content_type == "DOCUMENT":
        content["name"] = entry.name
    if message.text:
        content["text"] = message.text
    return content
