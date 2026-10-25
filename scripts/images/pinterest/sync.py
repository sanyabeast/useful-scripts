#!/usr/bin/env python3
"""Download pins from your Pinterest boards into a folder.

Pins on the profile board land in the destination root. Every other board
gets its own subfolder. Already downloaded pins are skipped by the pin id
stored in image metadata (JPEG EXIF XPComment, PNG tEXt, GIF comment, WebP
EXIF). Image bytes are not decoded or recompressed.

Usage:
    python sync.py --token ACCESS_TOKEN --dest D:\\pins
    python sync.py --token ACCESS_TOKEN --dest D:\\pins --profile-board "Quick saves" --workers 8
"""

from __future__ import annotations

import argparse
import json
import os
import queue
import re
import signal
import struct
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zlib
from pathlib import Path

import piexif

PIN_MARK = "pinterest:"
PIN_RE = re.compile(r"pinterest:(\d+)")
PNG_KEY = b"pinterest_pin_id"
PNG_SIG = b"\x89PNG\r\n\x1a\n"
SIZE_ORDER = ("1200x", "600x", "400x300", "150x150")
TYPE_WIDTH = {1: 1, 2: 1, 6: 1, 7: 1, 3: 2, 8: 2, 4: 4, 9: 4, 5: 8, 10: 8, 11: 4, 12: 8}
RESERVED_STEMS = {
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}
FOLDER_FORBIDDEN = '<>:"/\\|?*'
USER_AGENT = "pinterest-sync"


def to_snake(text: str, limit: int = 80) -> str:
    text = unicodedata.normalize("NFKC", text).lower()
    text = re.sub(r"[^\w]+", "_", text, flags=re.UNICODE)
    text = re.sub(r"_+", "_", text).strip("_")
    if len(text) > limit:
        text = text[:limit].rstrip("_")
    if text.casefold() in RESERVED_STEMS:
        text = f"{text}_file"
    return text


def pin_stem(pin: dict) -> str:
    title = str(pin.get("title") or "").strip()
    if title:
        source = title
    else:
        description = str(pin.get("description") or "").strip()
        source = description.splitlines()[0].strip() if description else ""
    return to_snake(source) or "untitled"


def safe_folder_name(name: str) -> str:
    cleaned = "".join("_" if char in FOLDER_FORBIDDEN else char for char in name)
    cleaned = cleaned.strip().rstrip(".")
    return cleaned or "board"


def decode_pin_id(raw: bytes | None) -> str | None:
    if not raw:
        return None
    for encoding in ("utf-16le", "latin-1"):
        text = raw.decode(encoding, errors="ignore").replace("\x00", "")
        match = PIN_RE.search(text)
        if match:
            return match.group(1)
    return None


def tiff_field_bytes(tiff: bytes, typ: int, count: int, field: bytes, order: str) -> bytes | None:
    if count <= 0 or count > 1_000_000:
        return None
    nbytes = TYPE_WIDTH.get(typ, 1) * count
    if nbytes <= 0 or nbytes > len(tiff):
        return None
    if nbytes <= 4:
        return field[:nbytes]
    offset = int.from_bytes(field, order)
    if offset < 0 or offset + nbytes > len(tiff):
        return None
    return tiff[offset:offset + nbytes]


def tiff_pin_id(tiff: bytes) -> str | None:
    if len(tiff) < 8:
        return None
    if tiff[:2] == b"II":
        order = "little"
    elif tiff[:2] == b"MM":
        order = "big"
    else:
        return None

    def u16(offset: int) -> int:
        return int.from_bytes(tiff[offset:offset + 2], order)

    def u32(offset: int) -> int:
        return int.from_bytes(tiff[offset:offset + 4], order)

    if u16(2) != 42:
        return None
    ifd = u32(4)
    seen: set[int] = set()
    while ifd and ifd not in seen and ifd + 2 <= len(tiff):
        seen.add(ifd)
        count = u16(ifd)
        if count > 512:
            return None
        pos = ifd + 2
        for _ in range(count):
            if pos + 12 > len(tiff):
                return None
            tag = u16(pos)
            typ = u16(pos + 2)
            nvals = u32(pos + 4)
            if tag == 0x9C9C:
                raw = tiff_field_bytes(tiff, typ, nvals, tiff[pos + 8:pos + 12], order)
                return decode_pin_id(raw)
            pos += 12
        if pos + 4 > len(tiff):
            return None
        ifd = u32(pos)
    return None


def exif_pin_id(payload: bytes) -> str | None:
    if payload.startswith(b"Exif\x00\x00"):
        payload = payload[6:]
    return tiff_pin_id(payload)


def read_pin_id(path: Path) -> str | None:
    try:
        with path.open("rb") as handle:
            head = handle.read(12)
            handle.seek(0)
            if head.startswith(b"\xff\xd8"):
                return _jpeg_pin_id(handle)
            if head.startswith(PNG_SIG):
                return _png_pin_id(handle)
            if head.startswith((b"GIF87a", b"GIF89a")):
                return _gif_pin_id(handle.read())
            if head.startswith(b"RIFF"):
                return _webp_pin_id(handle)
    except OSError:
        return None
    return None


def _jpeg_pin_id(handle) -> str | None:
    if handle.read(2) != b"\xff\xd8":
        return None
    while True:
        marker = handle.read(1)
        if marker != b"\xff":
            return None
        while marker == b"\xff":
            marker = handle.read(1)
            if not marker:
                return None
        code = marker[0]
        if code in (0xDA, 0xD9):
            return None
        if code == 0x01 or 0xD0 <= code <= 0xD7:
            continue
        length_raw = handle.read(2)
        if len(length_raw) < 2:
            return None
        length = int.from_bytes(length_raw, "big")
        if length < 2:
            return None
        size = length - 2
        if code == 0xE1:
            payload = handle.read(size)
            if payload.startswith(b"Exif\x00\x00"):
                found = exif_pin_id(payload)
                if found:
                    return found
        else:
            handle.seek(size, 1)


def _png_pin_id(handle) -> str | None:
    if handle.read(8) != PNG_SIG:
        return None
    while True:
        header = handle.read(8)
        if len(header) < 8:
            return None
        length, chunk_type = struct.unpack(">I4s", header)
        if chunk_type in (b"IDAT", b"IEND"):
            return None
        data = handle.read(length)
        handle.read(4)
        if len(data) < length:
            return None
        if chunk_type == b"tEXt" and data.startswith(PNG_KEY + b"\x00"):
            value = data.split(b"\x00", 1)[1]
            if value.isdigit():
                return value.decode("ascii")
        if chunk_type == b"iTXt" and data.startswith(PNG_KEY + b"\x00"):
            parts = data.split(b"\x00")
            if len(parts) >= 5 and parts[-1].isdigit():
                return parts[-1].decode("ascii")


def _gif_header_end(data: bytes) -> int | None:
    if len(data) < 13 or not data.startswith((b"GIF87a", b"GIF89a")):
        return None
    end = 13
    if data[10] & 0x80:
        end += 3 * (2 ** ((data[10] & 0x07) + 1))
    if end > len(data):
        return None
    return end


def _gif_pin_id(data: bytes) -> str | None:
    span = _gif_comment_span(data)
    if not span:
        return None
    start, end = span
    return decode_pin_id(_gif_comment_payload(data[start:end]))


def _gif_comment_payload(block: bytes) -> bytes:
    if len(block) < 2 or block[0] != 0x21 or block[1] != 0xFE:
        return b""
    parts = []
    index = 2
    while index < len(block):
        size = block[index]
        index += 1
        if size == 0:
            break
        parts.append(block[index:index + size])
        index += size
    return b"".join(parts)


def _gif_comment_span(data: bytes) -> tuple[int, int] | None:
    index = _gif_header_end(data)
    if index is None:
        return None
    while index < len(data):
        kind = data[index]
        if kind == 0x3B:
            return None
        if kind == 0x21:
            start = index
            if index + 1 >= len(data):
                return None
            label = data[index + 1]
            index += 2
            parts = []
            while index < len(data):
                size = data[index]
                index += 1
                if size == 0:
                    break
                parts.append(data[index:index + size])
                index += size
            if label == 0xFE and decode_pin_id(b"".join(parts)):
                return start, index
            continue
        if kind == 0x2C:
            if index + 10 > len(data):
                return None
            packed = data[index + 9]
            index += 10
            if packed & 0x80:
                index += 3 * (2 ** ((packed & 0x07) + 1))
            if index >= len(data):
                return None
            index += 1
            while index < len(data):
                size = data[index]
                index += 1
                if size == 0:
                    break
                index += size
            continue
        return None
    return None


def _webp_pin_id(handle) -> str | None:
    header = handle.read(12)
    if header[:4] != b"RIFF" or header[8:12] != b"WEBP":
        return None
    while True:
        chunk = handle.read(8)
        if len(chunk) < 8:
            return None
        fourcc = chunk[:4]
        size = int.from_bytes(chunk[4:], "little")
        if fourcc == b"EXIF":
            payload = handle.read(size)
            return exif_pin_id(payload)
        handle.seek(size + (size & 1), 1)


def _pin_tiff(pin_id: str) -> bytes:
    comment = f"{PIN_MARK}{pin_id}\x00".encode("utf-16le")
    exif = {"0th": {piexif.ImageIFD.XPComment: comment}, "Exif": {}, "GPS": {}, "1st": {}, "thumbnail": None}
    dumped = piexif.dump(exif)
    if not dumped.startswith(b"Exif\x00\x00"):
        raise ValueError("piexif did not return an Exif block")
    return dumped[6:]


def _exif_block(data: bytes, pin_id: str) -> bytes:
    comment = f"{PIN_MARK}{pin_id}\x00".encode("utf-16le")
    fresh = {"0th": {piexif.ImageIFD.XPComment: comment}, "Exif": {}, "GPS": {}, "1st": {}, "thumbnail": None}
    try:
        exif = piexif.load(data)
        exif.setdefault("0th", {})
        exif["0th"][piexif.ImageIFD.XPComment] = comment
        exif["thumbnail"] = None
        dumped = piexif.dump(exif)
    except Exception:
        dumped = piexif.dump(fresh)
    if len(dumped) + 2 > 65535:
        dumped = piexif.dump(fresh)
    return dumped


def _splice_exif(data: bytes, dumped: bytes) -> bytes:
    if not data.startswith(b"\xff\xd8") or not dumped.startswith(b"Exif\x00\x00"):
        raise ValueError("not a jpeg")
    segment = b"\xff\xe1" + struct.pack(">H", len(dumped) + 2) + dumped
    out = bytearray(data[:2])
    index = 2
    inserted = False
    while index + 1 < len(data):
        if data[index] != 0xFF:
            break
        marker_start = index
        index += 1
        while index < len(data) and data[index] == 0xFF:
            index += 1
        if index >= len(data):
            break
        code = data[index]
        index += 1
        if code in (0xDA, 0xD9):
            if not inserted:
                out += segment
            out += data[marker_start:]
            return bytes(out)
        if code == 0x01 or 0xD0 <= code <= 0xD7:
            out += data[marker_start:index]
            continue
        if index + 2 > len(data):
            out += data[marker_start:]
            return bytes(out)
        length = int.from_bytes(data[index:index + 2], "big")
        end = index + length
        if length < 2 or end > len(data):
            out += data[marker_start:]
            return bytes(out)
        payload = data[index + 2:end]
        if code == 0xE1 and payload.startswith(b"Exif\x00\x00"):
            if not inserted:
                out += segment
                inserted = True
            index = end
            continue
        if not inserted and not 0xE0 <= code <= 0xEF:
            out += segment
            inserted = True
        out += data[marker_start:end]
        index = end
    if not inserted:
        out += segment
    if index < len(data):
        out += data[index:]
    return bytes(out)


def embed_jpeg(data: bytes, pin_id: str) -> bytes:
    return _splice_exif(data, _exif_block(data, pin_id))


def _png_text_chunk(pin_id: str) -> bytes:
    payload = PNG_KEY + b"\x00" + pin_id.encode("ascii")
    crc = zlib.crc32(b"tEXt" + payload) & 0xFFFFFFFF
    return struct.pack(">I", len(payload)) + b"tEXt" + payload + struct.pack(">I", crc)


def embed_png(data: bytes, pin_id: str) -> bytes:
    if not data.startswith(PNG_SIG):
        raise ValueError("not a png")
    chunk = _png_text_chunk(pin_id)
    out = bytearray(PNG_SIG)
    index = 8
    inserted = False
    while index + 8 <= len(data):
        length = int.from_bytes(data[index:index + 4], "big")
        chunk_type = data[index + 4:index + 8]
        end = index + 12 + length
        if end > len(data):
            break
        body = data[index + 8:index + 8 + length]
        if chunk_type == b"tEXt" and body.startswith(PNG_KEY + b"\x00"):
            index = end
            continue
        if not inserted and chunk_type == b"IDAT":
            out += chunk
            inserted = True
        out += data[index:end]
        index = end
        if chunk_type == b"IEND":
            break
    if not inserted:
        raise ValueError("png has no IDAT")
    return bytes(out)


def _gif_comment_block(pin_id: str) -> bytes:
    payload = f"{PIN_MARK}{pin_id}".encode("ascii")
    return b"\x21\xFE" + bytes([len(payload)]) + payload + b"\x00"


def embed_gif(data: bytes, pin_id: str) -> bytes:
    block = _gif_comment_block(pin_id)
    span = _gif_comment_span(data)
    if span:
        start, end = span
        return data[:start] + block + data[end:]
    header_end = _gif_header_end(data)
    if header_end is None:
        raise ValueError("not a gif")
    return data[:header_end] + block + data[header_end:]


def _webp_chunks(data: bytes) -> list[tuple[bytes, bytes]]:
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        raise ValueError("not a webp")
    chunks = []
    index = 12
    while index + 8 <= len(data):
        fourcc = data[index:index + 4]
        size = int.from_bytes(data[index + 4:index + 8], "little")
        start = index + 8
        end = start + size
        if end > len(data):
            break
        chunks.append((fourcc, data[start:end]))
        index = end + (size & 1)
    if not chunks:
        raise ValueError("webp has no chunks")
    return chunks


def _build_webp(chunks: list[tuple[bytes, bytes]]) -> bytes:
    body = bytearray()
    for fourcc, payload in chunks:
        body += fourcc
        body += len(payload).to_bytes(4, "little")
        body += payload
        if len(payload) & 1:
            body += b"\x00"
    return b"RIFF" + (len(body) + 4).to_bytes(4, "little") + b"WEBP" + body


def embed_webp(data: bytes, pin_id: str) -> bytes:
    chunks = _webp_chunks(data)
    if chunks[0][0] != b"VP8X":
        raise ValueError("webp has no VP8X header, pin id cannot be stored")
    flags = bytearray(chunks[0][1])
    if len(flags) < 4:
        raise ValueError("short VP8X chunk")
    word = int.from_bytes(flags[:4], "little") | 0x08
    flags[:4] = word.to_bytes(4, "little")
    chunks[0] = (b"VP8X", bytes(flags))
    exif = (b"EXIF", _pin_tiff(pin_id))
    rebuilt = [(fourcc, payload) for fourcc, payload in chunks if fourcc != b"EXIF"]
    output = []
    inserted = False
    for fourcc, payload in rebuilt:
        if fourcc == b"XMP " and not inserted:
            output.append(exif)
            inserted = True
        output.append((fourcc, payload))
    if not inserted:
        output.append(exif)
    return _build_webp(output)


def embed(data: bytes, pin_id: str) -> tuple[str, bytes]:
    if data.startswith(b"\xff\xd8"):
        return ".jpg", embed_jpeg(data, pin_id)
    if data.startswith(PNG_SIG):
        return ".png", embed_png(data, pin_id)
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ".gif", embed_gif(data, pin_id)
    if len(data) >= 12 and data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return ".webp", embed_webp(data, pin_id)
    raise ValueError("unsupported image type")


def image_url(media: dict | None) -> str | None:
    if not isinstance(media, dict):
        return None
    images = media.get("images")
    if not isinstance(images, dict):
        items = media.get("items")
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict) and isinstance(item.get("images"), dict):
                    images = item["images"]
                    break
    if isinstance(images, dict):
        for key in SIZE_ORDER:
            info = images.get(key)
            if isinstance(info, dict) and info.get("url"):
                return str(info["url"])
        for info in images.values():
            if isinstance(info, dict) and info.get("url"):
                return str(info["url"])
    cover = media.get("cover_image_url")
    if isinstance(cover, str) and cover:
        return cover
    return None


class FolderNames:
    def __init__(self, folder: Path):
        self.folder = folder
        self.used = set()
        if folder.is_dir():
            self.used = {path.name.casefold() for path in folder.iterdir() if path.is_file()}
        self.lock = threading.Lock()

    def take(self, stem: str, ext: str) -> Path:
        with self.lock:
            name = f"{stem}{ext}"
            number = 2
            while name.casefold() in self.used:
                name = f"{stem}_{number}{ext}"
                number += 1
            self.used.add(name.casefold())
            return self.folder / name

    def release(self, path: Path) -> None:
        with self.lock:
            self.used.discard(path.name.casefold())


def api_get(api_base: str, token: str, path: str, params: dict) -> dict:
    return call_interruptible(_api_get, api_base, token, path, params)


def _api_get(api_base: str, token: str, path: str, params: dict) -> dict:
    query = urllib.parse.urlencode(params)
    url = f"{api_base}{path}"
    if query:
        url = f"{url}?{query}"
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}", "User-Agent": USER_AGENT})
    delay = 2
    last_error = None
    for _ in range(5):
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            body = error.read().decode("utf-8", "replace")
            if error.code == 429:
                last_error = f"API 429 {path}: {body}"
                reset = error.headers.get("x-ratelimit-reset")
                wait = int(reset) if reset and reset.isdigit() else delay
                time.sleep(min(wait, 60))
                delay *= 2
                continue
            raise RuntimeError(f"API {error.code} {path}: {body}") from error
        except urllib.error.URLError as error:
            last_error = str(error.reason)
            time.sleep(delay)
            delay *= 2
    raise RuntimeError(last_error or f"API failed {path}")


def list_items(api_base: str, token: str, path: str, params: dict) -> list[dict]:
    items: list[dict] = []
    bookmark = None
    seen: set[str] = set()
    while True:
        query = dict(params)
        if bookmark:
            if bookmark in seen:
                return items
            seen.add(bookmark)
            query["bookmark"] = bookmark
        page = api_get(api_base, token, path, query)
        items.extend(page.get("items") or [])
        bookmark = page.get("bookmark")
        if not bookmark:
            return items


def fetch_bytes(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    delay = 1
    last_error: Exception | None = None
    for _ in range(3):
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                return response.read()
        except Exception as error:
            last_error = error
            time.sleep(delay)
            delay *= 2
    raise RuntimeError(str(last_error))


def index_existing(dest: Path) -> set[str]:
    found: set[str] = set()
    if not dest.exists():
        return found
    for path in dest.rglob("*"):
        if not path.is_file():
            continue
        pin_id = read_pin_id(path)
        if pin_id:
            found.add(pin_id)
    return found


def download_one(pin: dict, folder: Path, names: FolderNames) -> Path:
    pin_id = str(pin["id"])
    url = image_url(pin.get("media"))
    if not url:
        raise RuntimeError("no image url")
    data = fetch_bytes(url)
    ext, embedded = embed(data, pin_id)
    path = names.take(pin_stem(pin), ext)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        partial = path.with_name(path.name + ".part")
        partial.write_bytes(embedded)
        os.replace(partial, path)
    except Exception:
        partial = path.with_name(path.name + ".part")
        partial.unlink(missing_ok=True)
        names.release(path)
        raise
    if read_pin_id(path) != pin_id:
        path.unlink(missing_ok=True)
        names.release(path)
        raise RuntimeError("metadata roundtrip failed")
    return path


def call_interruptible(func, *args):
    box: dict = {}

    def runner():
        try:
            box["value"] = func(*args)
        except BaseException as exc:
            box["error"] = exc

    thread = threading.Thread(target=runner, daemon=True)
    thread.start()
    while thread.is_alive():
        thread.join(0.2)
    if "error" in box:
        raise box["error"]
    return box.get("value")


def migrate_profile_folder(dest: Path, profile_board: str) -> None:
    legacy = dest / safe_folder_name(profile_board)
    try:
        if not legacy.is_dir() or legacy.resolve() == dest.resolve():
            return
    except OSError:
        return
    used = {path.name.casefold() for path in dest.iterdir() if path.is_file()}
    for path in list(legacy.iterdir()):
        if not path.is_file():
            continue
        name = path.name
        stem, ext = path.stem, path.suffix
        number = 2
        while name.casefold() in used:
            name = f"{stem}_{number}{ext}"
            number += 1
        used.add(name.casefold())
        path.rename(dest / name)
        print(name, flush=True)
    try:
        legacy.rmdir()
    except OSError:
        pass


def run_downloads(jobs: list[tuple], workers: int, dest: Path) -> tuple[int, int]:
    pending: queue.Queue = queue.Queue()
    for job in jobs:
        pending.put(job)
    saved = 0
    errors = 0
    lock = threading.Lock()
    stop = threading.Event()

    def worker():
        nonlocal saved, errors
        while not stop.is_set():
            try:
                pin, folder, names = pending.get_nowait()
            except queue.Empty:
                return
            try:
                path = download_one(pin, folder, names)
            except Exception as error:
                with lock:
                    errors += 1
                print(f"error {pin.get('id')}: {error}", file=sys.stderr, flush=True)
            else:
                with lock:
                    saved += 1
                print(path.relative_to(dest).as_posix(), flush=True)
            finally:
                pending.task_done()

    count = min(max(1, workers), len(jobs))
    threads = [threading.Thread(target=worker, daemon=True) for _ in range(count)]
    for thread in threads:
        thread.start()
    try:
        while any(thread.is_alive() for thread in threads):
            for thread in threads:
                thread.join(0.2)
    except KeyboardInterrupt:
        stop.set()
        raise
    return saved, errors


def sync(token: str, dest: Path, profile_board: str, api_base: str, page_size: int, workers: int) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    for partial in dest.rglob("*.part"):
        if partial.is_file():
            partial.unlink(missing_ok=True)
    migrate_profile_folder(dest, profile_board)
    known = index_existing(dest)
    print(f"indexed {len(known)}", flush=True)
    boards = list_items(api_base, token, "/boards", {"page_size": page_size})
    jobs = []
    folders: dict[str, FolderNames] = {}
    skipped = 0
    for board in boards:
        board_id = str(board["id"])
        name = str(board.get("name") or "").strip()
        if name.casefold() == profile_board.casefold():
            folder = dest
        else:
            folder = dest / safe_folder_name(name)
        folder_key = str(folder)
        if folder_key not in folders:
            folders[folder_key] = FolderNames(folder)
        pins = list_items(api_base, token, f"/boards/{board_id}/pins", {"page_size": page_size})
        for pin in pins:
            pin_id = str(pin.get("id") or "")
            if not pin_id or pin_id in known:
                skipped += 1
                continue
            known.add(pin_id)
            jobs.append((pin, folder, folders[folder_key]))
    saved, errors = run_downloads(jobs, workers, dest)
    print(f"saved {saved}, skipped {skipped}, errors {errors}", flush=True)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Download Pinterest boards into a folder.")
    parser.add_argument("--token", required=True, help="OAuth access token")
    parser.add_argument("--dest", required=True, type=Path, help="Folder to sync into")
    parser.add_argument("--profile-board", default="Quick saves", help="Board saved into the destination root")
    parser.add_argument("--api-base", default="https://api.pinterest.com/v5", help="API root")
    parser.add_argument("--page-size", type=int, default=250, help="API page size, 1-250")
    parser.add_argument("--workers", type=int, default=8, help="Parallel image downloads")
    args = parser.parse_args()
    if not 1 <= args.page_size <= 250:
        parser.error("--page-size must be from 1 to 250")
    if args.workers < 1:
        parser.error("--workers must be >= 1")
    return args


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    signal.signal(signal.SIGINT, signal.default_int_handler)
    args = parse_args()
    try:
        sync(
            token=args.token,
            dest=args.dest.expanduser(),
            profile_board=args.profile_board,
            api_base=args.api_base.rstrip("/"),
            page_size=args.page_size,
            workers=args.workers,
        )
    except KeyboardInterrupt:
        print("\nstopped", file=sys.stderr, flush=True)
        raise SystemExit(130)
    except RuntimeError as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
