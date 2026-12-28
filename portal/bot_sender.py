"""Messenger bot sender for the school portal.

Sends attendance messages and rendered class recordings to Bale /
Telegram / Rubika groups assigned per class. The API contract mirrors
the school site script (Baci): Telegram and Bale share the Bot API
shape (multipart ``sendVideo``), Rubika is a two-step flow
(``requestSendFile`` -> upload -> ``sendFile``).

Messenger APIs cap a single file at 50 MB, so recordings are split
into 45 MB chunks (``ffmpeg -c copy -f segment`` remux when possible,
byte-slicing otherwise for already-segmentable containers) and every
chunk is sent with a part caption. Stdlib only: multipart bodies are
built by hand and streamed from disk.
"""
from __future__ import annotations

import json
import mimetypes
import os
import subprocess
import urllib.request
import urllib.error
import uuid

CHUNK_BYTES = 45 * 1024 * 1024  # 45 MB per part (messenger cap: 50 MB)
PLATFORMS = ("bale", "telegram", "rubika")
PLATFORM_LABELS = {"bale": "بله", "telegram": "تلگرام", "rubika": "روبیکا"}


class BotSendError(RuntimeError):
    pass


def chunk_indices(total: int, size: int = CHUNK_BYTES):
    """Yield (offset, length) byte ranges covering a file."""
    off = 0
    while off < total:
        n = min(size, total - off)
        yield off, n
        off += n


def split_media(source: str, workdir: str, size: int = CHUNK_BYTES) -> list:
    """Split *source* into <=size parts inside *workdir*; return paths.

    Prefers ``ffmpeg -c copy`` segment remux (fast, no re-encode) for
    mp4/webm/mkv; falls back to raw byte slicing. When the file already
    fits, an empty list is returned (caller sends the file directly).
    """
    total = os.path.getsize(source)
    if total <= size:
        return []
    os.makedirs(workdir, exist_ok=True)
    ext = os.path.splitext(source)[1].lower() or ".bin"
    pattern = os.path.join(workdir, "part%03d" + ext)
    seg_seconds = max(1, size // (total // 60 + 1))  # rough equal split
    try:
        subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", source,
             "-c", "copy", "-f", "segment", "-segment_time", str(seg_seconds),
             "-reset_timestamps", "1", pattern],
            check=True, timeout=3600, capture_output=True)
        parts = sorted(os.path.join(workdir, f) for f in os.listdir(workdir)
                       if f.startswith("part"))
        if parts and all(os.path.getsize(p) <= size for p in parts):
            return parts
    except Exception:
        pass
    # Fallback: raw byte slices (sendable as documents).
    parts = []
    with open(source, "rb") as fh:
        idx = 0
        while True:
            buf = fh.read(size)
            if not buf:
                break
            path = os.path.join(workdir, f"part{idx:03d}{ext}")
            with open(path, "wb") as out:
                out.write(buf)
            parts.append(path)
            idx += 1
    return parts


def _multipart_send(url: str, fields: dict, file_field: str, file_path: str,
                    timeout: int = 1800):
    """POST a streamed multipart/form-data request; return parsed JSON."""
    boundary = "----schoolportal" + uuid.uuid4().hex
    head = b""
    for name, value in fields.items():
        head += (f"--{boundary}\r\nContent-Disposition: form-data; "
                 f'name="{name}"\r\n\r\n{value}\r\n').encode("utf-8")
    filename = os.path.basename(file_path)
    ctype = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    head += (f"--{boundary}\r\nContent-Disposition: form-data; "
             f'name="{file_field}"; filename="{filename}"\r\n'
             f"Content-Type: {ctype}\r\n\r\n").encode("utf-8")
    tail = f"\r\n--{boundary}--\r\n".encode("utf-8")
    size = os.path.getsize(file_path)

    def gen():
        yield head
        with open(file_path, "rb") as fh:
            while True:
                buf = fh.read(1024 * 1024)
                if not buf:
                    break
                yield buf
        yield tail

    req = urllib.request.Request(url, data=gen(), method="POST")
    req.add_header("Content-Type", f"multipart/form-data; boundary={boundary}")
    req.add_header("Content-Length", str(len(head) + size + len(tail)))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        raise BotSendError(f"HTTP {exc.code}: {detail}") from exc
    except Exception as exc:  # noqa: BLE001
        raise BotSendError(str(exc)) from exc


def _json_post(url: str, payload: dict, timeout: int = 60):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        raise BotSendError(f"HTTP {exc.code}: {detail}") from exc
    except Exception as exc:  # noqa: BLE001
        raise BotSendError(str(exc)) from exc


def _endpoint(platform: str, token: str, method: str, settings: dict) -> str:
    if platform == "telegram":
        base = (settings.get("telegram_api_base") or "").strip() \
            or "https://api.telegram.org"
        return f"{base.rstrip('/')}/bot{token}/{method}"
    if platform == "bale":
        return f"https://tapi.bale.ai/bot{token}/{method}"
    if platform == "rubika":
        return f"https://botapi.rubika.ir/v3/{token}/{method}"
    raise BotSendError(f"platform نامعتبر: {platform}")


def _check_ok(resp: dict, platform: str):
    if platform in ("telegram", "bale"):
        if not resp.get("ok"):
            raise BotSendError(str(resp.get("description") or str(resp)[:200]))
    else:  # rubika: data.status == "OK"
        data = resp.get("data") or {}
        if str(data.get("status", "")).upper() != "OK" and resp.get("status") not in ("OK", None):
            raise BotSendError(str(resp)[:200])
    return resp


def send_text(platform: str, token: str, chat_id: str, text: str,
              settings: dict) -> dict:
    """Send a text message (used for attendance reports)."""
    token = (token or "").strip()
    if not token:
        raise BotSendError("توکن بات تنظیم نشده است")
    if platform == "rubika":
        resp = _json_post(_endpoint(platform, token, "sendMessage", settings),
                          {"chat_id": chat_id, "text": text})
    else:
        resp = _json_post(_endpoint(platform, token, "sendMessage", settings),
                          {"chat_id": chat_id, "text": text})
    return _check_ok(resp, platform)


def send_video_file(platform: str, token: str, chat_id: str, path: str,
                    caption: str, settings: dict) -> dict:
    """Send one video file (already <= 45 MB) to a chat."""
    token = (token or "").strip()
    if not token:
        raise BotSendError("توکن بات تنظیم نشده است")
    if platform in ("telegram", "bale"):
        resp = _multipart_send(
            _endpoint(platform, token, "sendVideo", settings),
            {"chat_id": str(chat_id), "caption": caption or ""},
            "video", path)
        return _check_ok(resp, platform)
    if platform == "rubika":
        # Step 1: request an upload slot.
        req = _json_post(_endpoint(platform, token, "requestSendFile", settings),
                         {"type": "Video", "chat_id": chat_id})
        data = req.get("data") or {}
        upload_url = data.get("upload_url") or (req.get("result") or {}).get("upload_url")
        if not upload_url:
            raise BotSendError(f"روبیکا upload_url برنگرداند: {str(req)[:200]}")
        # Step 2: upload the raw file bytes to the slot.
        up = _multipart_send(upload_url, {}, "file", path)
        file_id = ((up.get("data") or {}).get("file_id")
                   or (up.get("result") or {}).get("file_id")
                   or up.get("file_id"))
        if not file_id:
            raise BotSendError(f"روبیکا file_id برنگرداند: {str(up)[:200]}")
        # Step 3: send the file into the chat.
        resp = _json_post(_endpoint(platform, token, "sendFile", settings),
                          {"chat_id": chat_id, "file_id": file_id,
                           "text": caption or ""})
        return _check_ok(resp, platform)
    raise BotSendError(f"platform نامعتبر: {platform}")


def send_recording(platform: str, token: str, chat_id: str, path: str,
                   title: str, settings: dict, workdir: str,
                   chunk_bytes: int = CHUNK_BYTES) -> dict:
    """Send a (possibly >45 MB) recording, chunked at *chunk_bytes* per part."""
    parts = split_media(path, workdir, size=chunk_bytes)
    total = len(parts) or 1
    sent = 0
    sources = parts or [path]
    for i, part in enumerate(sources, 1):
        if total > 1:
            caption = (f"{title}\n" if title else "") + f"قسمت {i} از {total}"
        else:
            caption = title or ""
        send_video_file(platform, token, chat_id, part, caption, settings)
        sent += 1
    return {"platform": platform, "chat_id": str(chat_id), "parts": sent,
            "chunks": total}
