"""Zero-dependency stdlib media CLI implementation: vagaa-upload, vagaa-fetch, vagaa-diff.

Security & design invariants:
- Pure Python 3 stdlib (zero pip dependencies; optional Pillow acceleration for vagaa-diff).
- NEVER accepts ``--token`` on the command line (uses ``hud.creds.resolve_credentials``).
- NEVER prints credentials, Authorization headers, or credentialed URLs to stdout/stderr.
- NEVER follows 3xx HTTP redirects on credentialed requests.
- Preserves arbitrary reverse-proxy path prefixes when deriving ``/v1/assets/upload`` and
  ``/assets/<asset_id>`` from ``media_mcp_url``.
- Emits strictly one clean JSON line on stdout (or bare ``asset_id`` with ``--id-only``).
"""
from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import ssl
import stat
import struct
import sys
import tempfile
import time
from typing import Any
from urllib.parse import quote, urlsplit
import zlib

from . import creds, model, syncd

CHUNK_SIZE = 64 * 1024
MAX_JSON_RESP_BYTES = 2 * 1024 * 1024
UPLOAD_TIMEOUT_S = 120.0
FETCH_TIMEOUT_S = 120.0
DIFF_HIGH_THRESHOLD = 15

_EXT_BY_MIME = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/mpeg": ".mp3",
    "audio/flac": ".flac",
    "audio/ogg": ".ogg",
    "audio/mp4": ".m4a",
    "video/mp4": ".mp4",
    "video/webm": ".webm",
}

_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tif", ".tiff"})
_HTML_PREFIXES = (b"<!doctype html", b"<html", b"<head", b"<body", b"<script", b"<title", b"<!--")


def _emit_json(obj: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def _validate_png_stream(path: Path) -> tuple[bool, int | None, int | None, str, str]:
    """Streaming PNG chunk boundary + CRC32 validator (O(1) memory, detects mid-stream corruption)."""
    try:
        with path.open("rb") as fh:
            sig = fh.read(8)
            if sig != b"\x89PNG\r\n\x1a\n":
                return (False, None, None, "corrupted_png", "Invalid PNG signature")

            width: int | None = None
            height: int | None = None
            seen_ihdr = False
            seen_idat = False
            seen_iend = False
            chunk_idx = 0

            while True:
                hdr = fh.read(8)
                if not hdr:
                    break
                if len(hdr) < 8:
                    return (False, width, height, "truncated_png", "Truncated PNG chunk header")
                length = struct.unpack(">I", hdr[:4])[0]
                ctype = hdr[4:8]
                if length > 0x7FFFFFFF:
                    return (False, width, height, "corrupted_png", "Invalid PNG chunk length")

                if chunk_idx == 0:
                    if ctype != b"IHDR" or length != 13:
                        return (False, None, None, "corrupted_png", "PNG missing valid leading IHDR chunk")
                    seen_ihdr = True
                elif ctype == b"IHDR":
                    return (False, width, height, "corrupted_png", "Duplicate PNG IHDR chunk")
                elif ctype == b"IDAT":
                    seen_idat = True

                crc = zlib.crc32(ctype)
                ihdr_buf = bytearray() if ctype == b"IHDR" else None
                remaining = length
                while remaining > 0:
                    part = fh.read(min(CHUNK_SIZE, remaining))
                    if not part:
                        return (False, width, height, "truncated_png", f"Truncated PNG {ctype.decode('ascii', errors='replace')} chunk data")
                    crc = zlib.crc32(part, crc)
                    if ihdr_buf is not None:
                        ihdr_buf.extend(part)
                    remaining -= len(part)

                crc_bytes = fh.read(4)
                if len(crc_bytes) < 4:
                    return (False, width, height, "truncated_png", f"Truncated PNG {ctype.decode('ascii', errors='replace')} chunk CRC")
                expected_crc = struct.unpack(">I", crc_bytes)[0]
                if (crc & 0xFFFFFFFF) != expected_crc:
                    return (
                        False,
                        width,
                        height,
                        "corrupted_png",
                        f"PNG chunk {ctype.decode('ascii', errors='replace')} CRC32 mismatch",
                    )

                if ihdr_buf is not None:
                    if len(ihdr_buf) != 13:
                        return (False, None, None, "corrupted_png", "Invalid PNG IHDR chunk length")
                    w, h = struct.unpack(">II", ihdr_buf[:8])
                    if w <= 0 or h <= 0:
                        return (False, None, None, "corrupted_png", "PNG IHDR contains non-positive dimensions")
                    width, height = int(w), int(h)

                chunk_idx += 1
                if ctype == b"IEND":
                    if length != 0:
                        return (False, width, height, "corrupted_png", "PNG IEND chunk has non-zero length")
                    seen_iend = True
                    break

            if not seen_ihdr:
                return (False, None, None, "corrupted_png", "PNG missing IHDR chunk")
            if not seen_iend:
                return (False, width, height, "truncated_png", "Truncated or corrupted PNG stream (missing IEND trailer)")
            if not seen_idat:
                return (False, width, height, "corrupted_png", "PNG stream contains no IDAT image data")
            return (True, width, height, "", "")
    except OSError as exc:
        return (False, None, None, "read_error", f"Failed reading PNG stream: {exc.strerror or exc}")


_JPEG_SOF_MARKERS = frozenset({0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF})


def _validate_jpeg_stream(path: Path) -> tuple[bool, int | None, int | None, int, str, str]:
    """Streaming JPEG marker & segment-length parser (supports >256 KiB APP/EXIF, progressive scans, and trailing bytes).

    Structural invariants (ITU-T T.81):
    - Requires a structurally valid SOF frame header (valid precision, positive WxH, component count matching length),
      followed by at least one structurally valid SOS scan header and entropy stream, terminating at EOI (FF D9).
    - Once a valid SOI -> SOF -> SOS -> EOI stream terminates, trailing camera/XMP bytes after EOI are permitted
      and reported via ``trailing_bytes``.
    """
    try:
        file_size = os.stat(path).st_size
        with path.open("rb") as fh:
            soi = fh.read(2)
            if soi != b"\xff\xd8":
                return (False, None, None, 0, "corrupted_jpeg", "Invalid JPEG SOI signature")

            width: int | None = None
            height: int | None = None
            seen_sof = False
            seen_sos = False
            sof_components: set[int] = set()
            scanned_components: set[int] = set()
            pending_marker: int | None = None

            while True:
                if pending_marker is not None:
                    marker = pending_marker
                    pending_marker = None
                else:
                    b = fh.read(1)
                    if not b:
                        return (False, width, height, 0, "truncated_jpeg", "Truncated JPEG stream before EOI marker")
                    if b[0] != 0xFF:
                        return (False, width, height, 0, "corrupted_jpeg", "Unexpected non-marker byte in JPEG header")
                    while True:
                        b = fh.read(1)
                        if not b:
                            return (False, width, height, 0, "truncated_jpeg", "Truncated JPEG marker prefix")
                        if b[0] != 0xFF:
                            marker = b[0]
                            break

                if marker == 0x00:
                    return (False, width, height, 0, "corrupted_jpeg", "Invalid stuffed 0xFF00 outside JPEG entropy scan")
                if marker == 0xD9:  # EOI
                    if not seen_sof:
                        return (False, width, height, 0, "corrupted_jpeg", "JPEG missing required SOF frame header")
                    if not seen_sos:
                        return (False, width, height, 0, "corrupted_jpeg", "JPEG terminated at EOI before any SOS image scan")
                    if scanned_components != sof_components:
                        return (
                            False,
                            width,
                            height,
                            0,
                            "corrupted_jpeg",
                            "JPEG SOS scans do not cover all components declared in SOF",
                        )
                    trailing = max(0, file_size - fh.tell())
                    return (True, width, height, trailing, "", "")
                if marker == 0xD8:
                    return (False, width, height, 0, "corrupted_jpeg", "Unexpected duplicate SOI marker inside JPEG")
                if marker == 0x01 or (0xD0 <= marker <= 0xD7):
                    continue

                len_bytes = fh.read(2)
                if len(len_bytes) < 2:
                    return (False, width, height, 0, "truncated_jpeg", "Truncated JPEG segment length")
                seg_len = struct.unpack(">H", len_bytes)[0]
                if seg_len < 2:
                    return (False, width, height, 0, "corrupted_jpeg", "Invalid JPEG segment length (< 2)")
                payload_len = seg_len - 2
                cur_pos = fh.tell()
                if cur_pos + payload_len > file_size:
                    return (False, width, height, 0, "truncated_jpeg", "Truncated JPEG segment payload")

                if marker in _JPEG_SOF_MARKERS:
                    if seen_sof:
                        return (False, width, height, 0, "corrupted_jpeg", "Unexpected duplicate JPEG SOF frame header")
                    payload = fh.read(payload_len)
                    if len(payload) < payload_len:
                        return (False, width, height, 0, "truncated_jpeg", "Truncated JPEG SOF segment")
                    if payload_len < 6:
                        return (False, width, height, 0, "corrupted_jpeg", "JPEG SOF segment too short")
                    prec = payload[0]
                    h, w = struct.unpack(">HH", payload[1:5])
                    nf = payload[5]
                    if prec not in (8, 12, 16) or w <= 0 or h <= 0 or nf < 1 or payload_len != 6 + 3 * nf:
                        return (False, width, height, 0, "corrupted_jpeg", "Invalid JPEG SOF segment structure")
                    comps: set[int] = set()
                    for k in range(nf):
                        comp_id = payload[6 + 3 * k]
                        sampling = payload[6 + 3 * k + 1]
                        hi = (sampling >> 4) & 0x0F
                        vi = sampling & 0x0F
                        if comp_id in comps or hi == 0 or vi == 0:
                            return (False, width, height, 0, "corrupted_jpeg", "Invalid or duplicate JPEG SOF component descriptor")
                        comps.add(comp_id)
                    sof_components = comps
                    seen_sof = True
                    width, height = int(w), int(h)
                elif marker == 0xDA:  # SOS
                    if not seen_sof or not sof_components:
                        return (False, width, height, 0, "corrupted_jpeg", "JPEG SOS encountered before any valid SOF frame header")
                    sos_payload = fh.read(payload_len)
                    if len(sos_payload) < payload_len:
                        return (False, width, height, 0, "truncated_jpeg", "Truncated JPEG SOS segment")
                    if payload_len < 6:
                        return (False, width, height, 0, "corrupted_jpeg", "JPEG SOS segment too short")
                    ns = sos_payload[0]
                    if ns < 1 or ns > 4 or ns > len(sof_components) or payload_len != 4 + 2 * ns:
                        return (False, width, height, 0, "corrupted_jpeg", "Invalid JPEG SOS segment structure")
                    scan_comps: set[int] = set()
                    for j in range(ns):
                        cs = sos_payload[1 + 2 * j]
                        if cs not in sof_components or cs in scan_comps:
                            return (
                                False,
                                width,
                                height,
                                0,
                                "corrupted_jpeg",
                                f"JPEG SOS component selector {cs} is unknown or duplicated relative to SOF",
                            )
                        scan_comps.add(cs)
                else:
                    # Skip arbitrarily large APP/EXIF/ICC/DQT/DHT segments without 256 KiB cap
                    fh.seek(cur_pos + payload_len)

                if marker == 0xDA:  # SOS -> scan entropy-coded data until next non-stuffed/non-RST marker
                    seen_sos = True
                    saw_ff = False
                    entropy_bytes = 0
                    found_next_marker = False
                    while not found_next_marker:
                        chunk_start = fh.tell()
                        buf = fh.read(CHUNK_SIZE)
                        if not buf:
                            return (False, width, height, 0, "truncated_jpeg", "Truncated or corrupted JPEG stream (missing FF D9 EOI marker)")
                        i = 0
                        n = len(buf)
                        while i < n:
                            if saw_ff:
                                cur = buf[i]
                                if cur == 0xFF:
                                    i += 1
                                    continue
                                saw_ff = False
                                if cur == 0x00:
                                    entropy_bytes += 1
                                    i += 1
                                    continue
                                if 0xD0 <= cur <= 0xD7:
                                    i += 1
                                    continue
                                # Real marker encountered (EOI 0xD9 or next progressive scan/table marker)
                                pending_marker = cur
                                fh.seek(chunk_start + i + 1)
                                found_next_marker = True
                                break
                            idx = buf.find(b"\xff", i)
                            if idx == -1:
                                entropy_bytes += n - i
                                break
                            entropy_bytes += idx - i
                            saw_ff = True
                            i = idx + 1
                    if entropy_bytes <= 0:
                        return (False, width, height, 0, "corrupted_jpeg", "JPEG SOS scan contains no entropy-coded image data")
                    scanned_components.update(scan_comps)
    except OSError as exc:
        return (False, None, None, 0, "read_error", f"Failed reading JPEG stream: {exc.strerror or exc}")


def inspect_media_file(path: Path) -> dict[str, Any]:
    """Single-pass 64 KiB streaming scan: compute SHA-256, size_bytes & fast magic/truncation checks."""
    try:
        st = os.stat(path)
    except OSError as exc:
        return {"ok": False, "error_code": "file_not_found", "error": f"Cannot access file: {exc.strerror or exc}"}

    if not stat.S_ISREG(st.st_mode):
        return {"ok": False, "error_code": "not_regular_file", "error": "Target path is not a regular file"}

    h = hashlib.sha256()
    size_bytes = 0
    head = bytearray()
    tail = bytearray()

    try:
        with path.open("rb") as fh:
            while True:
                chunk = fh.read(CHUNK_SIZE)
                if not chunk:
                    break
                h.update(chunk)
                size_bytes += len(chunk)
                if len(head) < 512:
                    need = 512 - len(head)
                    head.extend(chunk[:need])
                if len(chunk) >= 64:
                    tail = bytearray(chunk[-64:])
                else:
                    tail.extend(chunk)
                    if len(tail) > 64:
                        del tail[:-64]
    except OSError as exc:
        return {"ok": False, "error_code": "read_error", "error": f"Failed reading file: {exc.strerror or exc}"}

    if size_bytes <= 0:
        return {"ok": False, "error_code": "empty_file", "error": "File is empty (0 bytes)"}

    head_b = bytes(head)
    tail_b = bytes(tail)
    head_ltrim = head_b.lstrip().lower()
    if any(head_ltrim.startswith(pfx) for pfx in _HTML_PREFIXES):
        return {
            "ok": False,
            "error_code": "html_disguised_as_media",
            "error": "File appears to be an HTML document rather than binary media",
        }

    ext = path.suffix.lower()
    mime = "application/octet-stream"
    width: int | None = None
    height: int | None = None

    trailing_bytes = 0
    if head_b.startswith(b"\x89PNG\r\n\x1a\n"):
        mime = "image/png"
        ok_png, width, height, err_code, err_msg = _validate_png_stream(path)
        if not ok_png:
            return {"ok": False, "error_code": err_code, "error": err_msg}
    elif head_b.startswith(b"\xff\xd8"):
        mime = "image/jpeg"
        ok_jpg, width, height, trailing_bytes, err_code, err_msg = _validate_jpeg_stream(path)
        if not ok_jpg:
            return {"ok": False, "error_code": err_code, "error": err_msg}
    elif len(head_b) >= 12 and head_b[:4] == b"RIFF" and head_b[8:12] == b"WEBP":
        mime = "image/webp"
        riff_len = struct.unpack("<I", head_b[4:8])[0]
        if size_bytes < 12 or size_bytes < min(riff_len + 8, 20):
            return {
                "ok": False,
                "error_code": "truncated_webp",
                "error": "Truncated WebP RIFF container",
            }
    elif head_b.startswith((b"GIF87a", b"GIF89a")):
        mime = "image/gif"
        if len(head_b) >= 10:
            width, height = struct.unpack("<HH", head_b[6:10])
    elif len(head_b) >= 12 and head_b[:4] == b"RIFF" and head_b[8:12] == b"WAVE":
        mime = "audio/wav"
    elif head_b.startswith(b"fLaC"):
        mime = "audio/flac"
    elif head_b.startswith(b"OggS"):
        mime = "audio/ogg"
    elif head_b.startswith(b"ID3") or (len(head_b) >= 2 and head_b[0] == 0xFF and (head_b[1] & 0xE0) == 0xE0):
        mime = "audio/mpeg"
    elif len(head_b) >= 12 and head_b[4:8] == b"ftyp":
        mime = "video/mp4" if ext in (".mp4", ".mov") else "audio/mp4"
    elif ext in _IMAGE_EXTS:
        return {
            "ok": False,
            "error_code": "invalid_media_magic",
            "error": f"File extension {ext} does not match recognized image magic bytes",
        }

    out_meta: dict[str, Any] = {
        "ok": True,
        "sha256": h.hexdigest(),
        "size_bytes": size_bytes,
        "mime": mime,
        "width": width,
        "height": height,
    }
    if trailing_bytes > 0:
        out_meta["trailing_bytes"] = trailing_bytes
    return out_meta


def _open_http_connection(target_url: str, *, timeout: float) -> tuple[http.client.HTTPConnection, str]:
    """Open a direct HTTPConnection/HTTPSConnection (never follows 3xx redirects)."""
    parts = urlsplit(target_url)
    scheme = parts.scheme.lower()
    host = parts.hostname or ""
    port = parts.port or (443 if scheme == "https" else 80)
    path_q = parts.path or "/"
    if parts.query:
        path_q = f"{path_q}?{parts.query}"
    if scheme == "https":
        ctx = ssl.create_default_context()
        conn: http.client.HTTPConnection = http.client.HTTPSConnection(host, port, timeout=timeout, context=ctx)
    else:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
    return (conn, path_q)


def _stream_upload_once(
    *,
    upload_url: str,
    file_path: Path,
    size_bytes: int,
    headers: dict[str, str],
    timeout_s: float = UPLOAD_TIMEOUT_S,
) -> tuple[int, dict[str, str], bytes]:
    conn, path_q = _open_http_connection(upload_url, timeout=timeout_s)
    try:
        conn.putrequest("POST", path_q, skip_accept_encoding=False)
        for k, v in headers.items():
            conn.putheader(k, v)
        conn.endheaders()
        with file_path.open("rb") as fh:
            remaining = size_bytes
            while remaining > 0:
                chunk = fh.read(min(CHUNK_SIZE, remaining))
                if not chunk:
                    raise OSError("Unexpected EOF while streaming upload")
                conn.send(chunk)
                remaining -= len(chunk)
        resp = conn.getresponse()
        status = int(resp.status)
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        body = resp.read(MAX_JSON_RESP_BYTES + 1)
        return (status, resp_headers, body)
    finally:
        conn.close()


_SIMPLE_ASCII_TAG_RE = re.compile(r"^[A-Za-z0-9._:/-]+$")


def _normalize_upload_tags(tags: str) -> tuple[list[str], list[str]]:
    """Return ``(clean_tags, normalized_tags)`` from a comma-separated CLI ``--tags`` string."""
    if not tags:
        return ([], [])
    clean = [t.strip() for t in tags.split(",") if t.strip()]
    norm: list[str] = []
    for t in clean:
        low = t.lower()
        if low not in norm:
            norm.append(low)
    return (clean, norm)


def _encode_upload_tags_header(clean_tags: list[str]) -> str:
    """Encode tags for ``X-Tags`` / ``X-Media-Tags`` without server-incompatible ``%XX`` escaping.

    Simple pure-ASCII tag lists are sent as literal comma-separated ``a,b``; complex tags
    (CJK, internal spaces, ``+``, etc.) are sent as an ASCII-escaped JSON array
    ``json.dumps(clean_tags, ensure_ascii=True)`` supported natively by ``media-mcp/upload_api.py``.
    """
    if not clean_tags:
        return ""
    if all(_SIMPLE_ASCII_TAG_RE.match(t) for t in clean_tags):
        return ",".join(clean_tags)
    return json.dumps(clean_tags, ensure_ascii=True, separators=(",", ":"))


def _compute_upload_idempotency_key(
    *,
    sha256: str,
    private: bool,
    filename: str,
    note: str,
    normalized_tags: list[str],
) -> str:
    """Compute a deterministic Idempotency-Key covering content hash + all upload metadata."""
    payload = json.dumps(
        {
            "sha256": sha256,
            "private": bool(private),
            "filename": filename,
            "note": (note or "").strip(),
            "tags": normalized_tags,
        },
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    digest = hashlib.sha256(payload).hexdigest()
    return f"vagaa-u2-{digest[:40]}"


def upload_file(
    file_path: Path,
    *,
    private: bool = False,
    note: str = "",
    tags: str = "",
    credentials_stdin: bool = False,
    url_override: str = "",
    cache_dir: Path | None = None,
    config_dir: Path | None = None,
    notify_hud: bool = True,
    timeout_s: float = UPLOAD_TIMEOUT_S,
) -> tuple[int, dict[str, Any]]:
    """Pre-scan and 64 KiB stream-upload `file_path` to `<prefix>/v1/assets/upload`."""
    meta = inspect_media_file(file_path)
    if not meta.get("ok"):
        return (1, meta)

    try:
        gw_url, token, _src = creds.resolve_credentials(
            credentials_stdin=credentials_stdin,
            config_dir=config_dir,
            url_override=url_override,
        )
    except creds.CredentialError as exc:
        return (2, {"ok": False, "error_code": "invalid_gateway_url", "error": str(exc)})
    if not gw_url or not token:
        return (
            2,
            {
                "ok": False,
                "error_code": "credential_unavailable",
                "error": "No media gateway credentials available (run `vagaa-hud auth` or pass --credentials-stdin)",
            },
        )

    basename = file_path.name
    enc_name = quote(basename, safe="")
    try:
        endpoint = creds.build_gateway_url(gw_url, "/v1/assets/upload") + f"?filename={enc_name}"
        mcp_url = creds.normalize_mcp_url(gw_url)
    except creds.CredentialError as exc:
        return (2, {"ok": False, "error_code": "invalid_gateway_url", "error": str(exc)})

    sha256 = str(meta["sha256"])
    size_bytes = int(meta["size_bytes"])
    priv_str = "true" if private else "false"
    clean_note = note.strip() if note else ""
    clean_tags, norm_tags = _normalize_upload_tags(tags)
    idem_key = _compute_upload_idempotency_key(
        sha256=sha256,
        private=private,
        filename=basename,
        note=clean_note,
        normalized_tags=norm_tags,
    )

    headers: dict[str, str] = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/octet-stream",
        "Content-Length": str(size_bytes),
        "Idempotency-Key": idem_key,
        "X-Media-SHA256": sha256,
        "X-Content-SHA256": sha256,
        "X-Media-Filename": enc_name,
        "X-Filename": enc_name,
        "X-Media-Private": priv_str,
        "X-Private": priv_str,
    }
    if clean_note:
        enc_note = quote(clean_note, safe="")
        headers["X-Media-Note"] = enc_note
        headers["X-Note"] = enc_note
    if clean_tags:
        enc_tags = _encode_upload_tags_header(clean_tags)
        headers["X-Media-Tags"] = enc_tags
        headers["X-Tags"] = enc_tags

    status = 0
    body = b""
    for attempt in range(3):
        try:
            status, _rh, body = _stream_upload_once(
                upload_url=endpoint,
                file_path=file_path,
                size_bytes=size_bytes,
                headers=headers,
                timeout_s=timeout_s,
            )
        except (OSError, http.client.HTTPException) as exc:
            if attempt < 2:
                time.sleep(0.4 * (attempt + 1))
                continue
            return (1, {"ok": False, "error_code": "network_error", "error": f"Upload failed: {exc}"})

        if status in (301, 302, 303, 307, 308):
            return (
                1,
                {
                    "ok": False,
                    "error_code": "redirect_refused",
                    "status": status,
                    "error": f"Refused HTTP {status} redirect on credentialed upload",
                },
            )
        if status == 409 and attempt < 2:
            try:
                err_doc = json.loads(body.decode("utf-8", errors="replace"))
            except ValueError:
                err_doc = {}
            err_str = json.dumps(err_doc, ensure_ascii=False).lower()
            if "in_progress" in err_str or "in progress" in err_str:
                time.sleep(0.5 * (attempt + 1))
                continue
        break

    if len(body) > MAX_JSON_RESP_BYTES:
        return (1, {"ok": False, "error_code": "oversized_response", "status": status, "error": "Gateway response exceeded size limit"})

    doc: dict[str, Any] = {}
    if body:
        try:
            parsed = json.loads(body.decode("utf-8", errors="replace"))
            if isinstance(parsed, dict):
                doc = parsed
        except ValueError:
            doc = {}

    if status < 200 or status >= 300:
        err_msg = str(doc.get("error") or doc.get("detail") or f"HTTP {status}")
        code = "auth_failed" if status == 401 else ("forbidden" if status == 403 else f"http_{status}")
        return (1, {"ok": False, "error_code": code, "status": status, "error": model.sanitize_error(err_msg, 120)})

    asset_id = model.sanitize_id(doc.get("asset_id") or doc.get("id"))
    if not asset_id:
        return (1, {"ok": False, "error_code": "missing_asset_id", "error": "Gateway response did not contain a valid asset_id"})

    result: dict[str, Any] = {
        "ok": True,
        "asset_id": asset_id,
        "mime": str(doc.get("mime") or doc.get("content_type") or meta["mime"]),
        "width": doc.get("width") if isinstance(doc.get("width"), int) else meta.get("width"),
        "height": doc.get("height") if isinstance(doc.get("height"), int) else meta.get("height"),
        "size_bytes": doc.get("size_bytes") if isinstance(doc.get("size_bytes"), int) else size_bytes,
        "sha256": str(doc.get("sha256") or sha256),
        "deduplicated": bool(doc.get("deduplicated", False)),
        "filename": str(doc.get("filename") or basename),
    }
    if doc.get("idempotent_replay") is True:
        result["idempotent_replay"] = True

    if notify_hud:
        try:
            cdir = cache_dir or model.default_cache_dir()
            # Strictly write receipt ONLY into the scope computed from THIS request's URL + token
            scope = model.compute_scope_id(mcp_url, token)
            if scope:
                syncd.record_upload_receipt(
                    {
                        "asset_id": asset_id,
                        "filename": basename,
                        "mime": result["mime"],
                        "width": result["width"],
                        "height": result["height"],
                        "size_bytes": result["size_bytes"],
                        "private": private,
                        "deduplicated": result["deduplicated"],
                    },
                    cache_dir=cdir,
                    scope=scope,
                    gateway_origin=model.normalize_mcp_endpoint_to_gateway_origin(mcp_url),
                )
        except Exception:
            pass

    return (0, result)


def _doc_matches_job_id(doc: dict[str, Any], job_id: str, *, tool_name: str = "") -> bool:
    """Reuse canonical status/list identity matcher from ``hud.syncd``."""
    return syncd.status_doc_matches_target(doc, job_id, tool_name=tool_name)


def _extract_final_asset_id(doc: dict[str, Any], *, tool_name: str) -> str:
    """Extract ONLY explicit final artifact asset_id (never fall back to shots[] or unmarked artifacts[])."""
    for key in ("final_asset_id", "output_asset_id", "asset_id"):
        aid = model.sanitize_id(doc.get(key))
        if aid and aid.startswith("as-"):
            return aid
    for container_key in ("final", "output"):
        sub = doc.get(container_key)
        if isinstance(sub, dict):
            aid = model.sanitize_id(sub.get("asset_id"))
            if aid and aid.startswith("as-"):
                return aid

    # Never fall back to `shots[]` or unmarked `artifacts[]` (intermediates are NOT final products).
    if tool_name in ("workflow_status", "director_status") and not doc.get("shots"):
        arts = doc.get("artifacts")
        if isinstance(arts, list) and arts:
            for item in arts:
                if isinstance(item, dict) and (
                    item.get("is_final") is True
                    or str(item.get("role") or "").lower() == "final"
                    or str(item.get("kind") or "").lower() == "final"
                ):
                    aid = model.sanitize_id(item.get("asset_id"))
                    if aid and aid.startswith("as-"):
                        return aid
    return ""


def _probes_for_job_id(job_id: str) -> list[tuple[str, dict[str, Any]]]:
    """Map real media-mcp job/run ID prefixes (and legacy shorthands) to MCP status tools."""
    if job_id.startswith(("image-", "img-")):
        return [("image_status", {"job_id": job_id})]
    if job_id.startswith(("video-", "vid-")):
        return [("video_status", {"job_id": job_id}), ("workflow_status", {"job_id": job_id})]
    if job_id.startswith(("music-", "mus-")):
        return [("music_status", {"job_id": job_id})]
    if job_id.startswith(("run-", "storyboard-", "sb-")):
        return [("storyboard_status", {"run_id": job_id}), ("director_status", {"run_id": job_id})]
    if job_id.startswith(("director-", "dir-")):
        return [("director_status", {"run_id": job_id}), ("workflow_status", {"job_id": job_id})]
    if job_id.startswith(("workflow-", "wf-", "chain-")):
        return [
            ("workflow_status", {"job_id": job_id}),
            ("director_status", {"run_id": job_id}),
            ("storyboard_status", {"run_id": job_id}),
        ]
    if job_id.startswith("shot-"):
        return [("video_status", {"job_id": job_id}), ("workflow_status", {"job_id": job_id})]
    return [
        ("image_status", {"job_id": job_id}),
        ("video_status", {"job_id": job_id}),
        ("music_status", {"job_id": job_id}),
        ("workflow_status", {"job_id": job_id}),
        ("storyboard_status", {"run_id": job_id}),
        ("director_status", {"run_id": job_id}),
    ]


def _resolve_asset_id_from_job(mcp_url: str, token: str, job_id: str) -> tuple[str, str, str]:
    """Resolve explicit final asset_id from a verified completed job/run status reply.

    Returns ``(asset_id, error_code, error_message)``.
    """
    client = syncd.StreamableMcpClient(mcp_url, token, timeout_s=15.0)
    non_terminal_status = ""
    for t_name, t_args in _probes_for_job_id(job_id):
        try:
            doc = client.call_tool(t_name, t_args)
        except syncd.PermanentAuthError as exc:
            if exc.is_token_invalid:
                raise
            # Scope-limited token may lack e.g. workflow.raw while holding director scope -> try next probe
            continue
        if isinstance(doc, dict) and _doc_matches_job_id(doc, job_id, tool_name=t_name):
            st = model.normalize_status(doc.get("status") or doc.get("state"))
            if st in model.DONE_STATUSES:
                aid = _extract_final_asset_id(doc, tool_name=t_name)
                if aid:
                    return (aid, "", "")
            elif st in (model.ACTIVE_STATUSES | model.FAILED_STATUSES):
                non_terminal_status = st
                return ("", "job_not_completed", f"Job {job_id} has not completed successfully (status={st})")
    # Fallback: scan jobs_list with exact job_id identity, conflict rejection & terminal success verification
    try:
        jlist = client.call_tool("jobs_list", {"limit": 30})
    except syncd.PermanentAuthError:
        raise
    if isinstance(jlist, dict) and isinstance(jlist.get("jobs"), list):
        for j in jlist["jobs"]:
            if isinstance(j, dict) and _doc_matches_job_id(j, job_id, tool_name="jobs_list"):
                st = model.normalize_status(j.get("status") or j.get("state"))
                if st in model.DONE_STATUSES:
                    aid = _extract_final_asset_id(j, tool_name="jobs_list")
                    if aid:
                        return (aid, "", "")
                elif st in (model.ACTIVE_STATUSES | model.FAILED_STATUSES):
                    non_terminal_status = st
                    return ("", "job_not_completed", f"Job {job_id} has not completed successfully (status={st})")
    if non_terminal_status:
        return ("", "job_not_completed", f"Job {job_id} has not completed successfully (status={non_terminal_status})")
    return ("", "asset_not_resolved", f"Could not resolve final asset_id for completed job {job_id}")


def fetch_asset(
    target: str,
    *,
    out_path: Path | None = None,
    credentials_stdin: bool = False,
    url_override: str = "",
    config_dir: Path | None = None,
    timeout_s: float = FETCH_TIMEOUT_S,
) -> tuple[int, dict[str, Any]]:
    """Stream-download an asset by `as-...` or `job_id`, verify SHA-256, and atomically save to disk."""
    clean_target = model.sanitize_id(target)
    if not clean_target:
        return (1, {"ok": False, "error_code": "invalid_target", "error": "Invalid asset_id or job_id"})

    try:
        gw_url, token, _src = creds.resolve_credentials(
            credentials_stdin=credentials_stdin,
            config_dir=config_dir,
            url_override=url_override,
        )
    except creds.CredentialError as exc:
        return (2, {"ok": False, "error_code": "invalid_gateway_url", "error": str(exc)})
    if not gw_url or not token:
        return (
            2,
            {
                "ok": False,
                "error_code": "credential_unavailable",
                "error": "No media gateway credentials available (run `vagaa-hud auth` or pass --credentials-stdin)",
            },
        )

    try:
        mcp_url = creds.normalize_mcp_url(gw_url)
    except creds.CredentialError as exc:
        return (2, {"ok": False, "error_code": "invalid_gateway_url", "error": str(exc)})

    asset_id = clean_target
    if not clean_target.startswith("as-"):
        try:
            resolved, res_err_code, res_err_msg = _resolve_asset_id_from_job(mcp_url, token, clean_target)
        except syncd.PermanentAuthError as exc:
            code = "auth_failed" if exc.is_token_invalid else "forbidden"
            return (1, {"ok": False, "error_code": code, "status": exc.status_code, "error": str(exc)})
        if not resolved:
            return (
                1,
                {
                    "ok": False,
                    "error_code": res_err_code or "asset_not_resolved",
                    "error": res_err_msg or f"Could not resolve asset_id for job {clean_target}",
                },
            )
        asset_id = resolved

    if not asset_id.startswith("as-") or "/" in asset_id or ".." in asset_id:
        return (1, {"ok": False, "error_code": "invalid_asset_id", "error": "Resolved asset_id is invalid"})

    download_url = creds.build_gateway_url(gw_url, f"/assets/{quote(asset_id, safe='')}")
    conn, path_q = _open_http_connection(download_url, timeout=timeout_s)
    tmp_path: Path | None = None
    try:
        conn.request("GET", path_q, headers={"Authorization": f"Bearer {token}"})
        resp = conn.getresponse()
        status = int(resp.status)
        if status in (301, 302, 303, 307, 308):
            return (
                1,
                {
                    "ok": False,
                    "error_code": "redirect_refused",
                    "status": status,
                    "error": f"Refused HTTP {status} redirect on credentialed download",
                },
            )
        if status == 206:
            return (
                1,
                {
                    "ok": False,
                    "error_code": "unexpected_partial_content",
                    "status": status,
                    "error": "Refused unexpected HTTP 206 Partial Content response",
                },
            )
        if status != 200:
            err_body = resp.read(4096).decode("utf-8", errors="replace")
            code = "auth_failed" if status == 401 else ("forbidden" if status == 403 else f"http_{status}")
            return (1, {"ok": False, "error_code": code, "status": status, "error": model.sanitize_error(err_body or f"HTTP {status}", 120)})

        mime = (resp.getheader("Content-Type") or "application/octet-stream").split(";", 1)[0].strip().lower()
        expected_sha = (resp.getheader("X-Media-SHA256") or resp.getheader("X-Content-SHA256") or "").strip().lower()
        raw_cl = resp.getheader("Content-Length")
        expected_len: int | None = None
        if raw_cl is not None:
            raw_cl_s = raw_cl.strip()
            if not raw_cl_s.isdigit():
                return (
                    1,
                    {
                        "ok": False,
                        "error_code": "invalid_content_length",
                        "error": "Server returned malformed Content-Length header",
                    },
                )
            expected_len = int(raw_cl_s)
            if expected_len <= 0:
                return (
                    1,
                    {
                        "ok": False,
                        "error_code": "empty_response",
                        "error": "Server declared empty (0-byte) asset body",
                    },
                )

        if out_path is not None:
            dest = out_path.expanduser().resolve()
            dest.parent.mkdir(parents=True, exist_ok=True)
        else:
            ext = _EXT_BY_MIME.get(mime, ".bin")
            default_dir = Path(tempfile.gettempdir()) / "vagaa-media"
            model.ensure_secure_dir(default_dir)
            dest = (default_dir / f"{asset_id}{ext}").resolve()

        if dest.is_symlink():
            return (1, {"ok": False, "error_code": "refused_symlink", "error": "Refusing to overwrite symlink output path"})

        tmp_path = dest.parent / f".{dest.name}.tmp.{os.getpid()}.{time.monotonic_ns()}"
        h = hashlib.sha256()
        total = 0
        o_nofollow = getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | o_nofollow, 0o600)
        try:
            with os.fdopen(fd, "wb") as fh:
                fd = -1
                while True:
                    chunk = resp.read(CHUNK_SIZE)
                    if not chunk:
                        break
                    fh.write(chunk)
                    h.update(chunk)
                    total += len(chunk)
                fh.flush()
                os.fsync(fh.fileno())
        finally:
            if fd >= 0:
                os.close(fd)

        if expected_len is not None and total != expected_len:
            return (
                1,
                {
                    "ok": False,
                    "error_code": "truncated_download",
                    "expected_bytes": expected_len,
                    "received_bytes": total,
                    "error": f"Downloaded size ({total} B) did not match Content-Length ({expected_len} B)",
                },
            )
        if total <= 0:
            return (
                1,
                {
                    "ok": False,
                    "error_code": "empty_response",
                    "error": "Downloaded asset stream was empty (0 bytes)",
                },
            )

        actual_sha = h.hexdigest()
        if expected_sha and actual_sha != expected_sha:
            return (
                1,
                {
                    "ok": False,
                    "error_code": "sha256_mismatch",
                    "error": "Downloaded asset SHA-256 did not match server header",
                },
            )

        os.replace(tmp_path, dest)
        tmp_path = None
        return (
            0,
            {
                "ok": True,
                "asset_id": asset_id,
                "path": str(dest),
                "size_bytes": total,
                "sha256": actual_sha,
                "mime": mime,
            },
        )
    except http.client.IncompleteRead as exc:
        return (
            1,
            {
                "ok": False,
                "error_code": "truncated_download",
                "error": f"Download stream interrupted before completion: {exc}",
            },
        )
    except (OSError, http.client.HTTPException) as exc:
        return (1, {"ok": False, "error_code": "network_error", "error": f"Fetch failed: {exc}"})
    finally:
        conn.close()
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Pure Python stdlib PNG codec (for zero-dep vagaa-diff when Pillow is absent)
# ---------------------------------------------------------------------------

def _paeth(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def _decode_png_rgb_stdlib(path: Path) -> tuple[int, int, bytearray] | None:
    """Decode non-interlaced 8-bit PNG (Gray/RGB/RGBA) to flat RGB bytearray using stdlib only."""
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if len(data) < 33 or data[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    pos = 8
    width = height = bit_depth = color_type = interlace = 0
    idat_parts: list[bytes] = []
    n = len(data)
    while pos + 12 <= n:
        length = struct.unpack(">I", data[pos : pos + 4])[0]
        ctype = data[pos + 4 : pos + 8]
        cdata_start = pos + 8
        cdata_end = cdata_start + length
        if cdata_end + 4 > n:
            return None
        cdata = data[cdata_start:cdata_end]
        pos = cdata_end + 4
        if ctype == b"IHDR":
            if length != 13:
                return None
            width, height, bit_depth, color_type, comp, filt, interlace = struct.unpack(">IIBBBBB", cdata)
            if bit_depth != 8 or comp != 0 or filt != 0 or interlace != 0:
                return None
            if color_type not in (0, 2, 6):
                return None
        elif ctype == b"IDAT":
            idat_parts.append(cdata)
        elif ctype == b"IEND":
            break
    if width <= 0 or height <= 0 or not idat_parts:
        return None
    bpp = {0: 1, 2: 3, 6: 4}[color_type]
    stride = width * bpp
    try:
        raw = zlib.decompress(b"".join(idat_parts))
    except zlib.error:
        return None
    if len(raw) < height * (stride + 1):
        return None

    prev_row = bytearray(stride)
    rgb = bytearray(width * height * 3)
    out_idx = 0
    in_idx = 0
    for _y in range(height):
        ftype = raw[in_idx]
        in_idx += 1
        row = bytearray(raw[in_idx : in_idx + stride])
        in_idx += stride
        if ftype == 1:
            for x in range(bpp, stride):
                row[x] = (row[x] + row[x - bpp]) & 0xFF
        elif ftype == 2:
            for x in range(stride):
                row[x] = (row[x] + prev_row[x]) & 0xFF
        elif ftype == 3:
            for x in range(stride):
                left = row[x - bpp] if x >= bpp else 0
                row[x] = (row[x] + ((left + prev_row[x]) >> 1)) & 0xFF
        elif ftype == 4:
            for x in range(stride):
                left = row[x - bpp] if x >= bpp else 0
                up = prev_row[x]
                up_left = prev_row[x - bpp] if x >= bpp else 0
                row[x] = (row[x] + _paeth(left, up, up_left)) & 0xFF
        elif ftype != 0:
            return None
        prev_row = row

        if color_type == 2:
            rgb[out_idx : out_idx + stride] = row
            out_idx += stride
        elif color_type == 6:
            for px in range(0, stride, 4):
                rgb[out_idx] = row[px]
                rgb[out_idx + 1] = row[px + 1]
                rgb[out_idx + 2] = row[px + 2]
                out_idx += 3
        else:  # color_type == 0 (grayscale)
            for px in range(stride):
                v = row[px]
                rgb[out_idx] = v
                rgb[out_idx + 1] = v
                rgb[out_idx + 2] = v
                out_idx += 3
    return (width, height, rgb)


def _encode_png_rgb_stdlib(path: Path, width: int, height: int, rgb: bytes | bytearray) -> None:
    """Encode flat RGB bytes to a valid standard PNG using stdlib zlib only."""
    def _chunk(ctype: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(ctype + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + ctype + payload + struct.pack(">I", crc)

    stride = width * 3
    raw_lines = bytearray()
    for y in range(height):
        raw_lines.append(0)  # filter type 0
        raw_lines.extend(rgb[y * stride : (y + 1) * stride])
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    png_bytes = (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(bytes(raw_lines), level=6))
        + _chunk(b"IEND", b"")
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.tmp.{os.getpid()}.{time.monotonic_ns()}"
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | o_nofollow, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fd = -1
            fh.write(png_bytes)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if fd >= 0:
            os.close(fd)
        if tmp.exists():
            try:
                os.unlink(tmp)
            except OSError:
                pass


def _heatmap_rgb(diff_val: int) -> tuple[int, int, int]:
    """Map 4x amplified difference [0..255] onto a darkroom-friendly thermal ramp."""
    v = max(0, min(255, diff_val * 4))
    if v < 85:
        return (v * 2, v // 2, 32 + v)
    if v < 170:
        t = v - 85
        return (170 + t, 42 + t * 2, max(0, 117 - t))
    t = v - 170
    return (255, min(255, 212 + t // 2), min(255, 32 + t * 2))


def diff_images(
    before_path: Path,
    after_path: Path,
    *,
    out_path: Path | None = None,
    allow_pillow: bool = True,
) -> tuple[int, dict[str, Any]]:
    """Compute RGB MAE, high-diff pixel ratio (>15/255), and render Before|After|4x Heatmap triptych."""
    if not before_path.is_file():
        return (1, {"ok": False, "error_code": "before_not_found", "error": f"Before image not found: {before_path}"})
    if not after_path.is_file():
        return (1, {"ok": False, "error_code": "after_not_found", "error": f"After image not found: {after_path}"})

    pil_image = None
    if allow_pillow:
        try:
            from PIL import Image as _PilImage  # type: ignore[import-not-found]
            pil_image = _PilImage
        except ImportError:
            pil_image = None

    width = height = 0
    rgb_a: bytearray | bytes = b""
    rgb_b: bytearray | bytes = b""
    resized = False
    backend = ""

    if pil_image is not None:
        try:
            im_a = pil_image.open(before_path).convert("RGB")
            im_b = pil_image.open(after_path).convert("RGB")
            if im_b.size != im_a.size:
                im_b = im_b.resize(im_a.size, pil_image.Resampling.BILINEAR)
                resized = True
            width, height = im_a.size
            rgb_a = im_a.tobytes()
            rgb_b = im_b.tobytes()
            backend = "pillow"
        except Exception as exc:
            return (1, {"ok": False, "error_code": "decode_error", "error": f"Failed decoding image: {exc}"})
    else:
        dec_a = _decode_png_rgb_stdlib(before_path)
        dec_b = _decode_png_rgb_stdlib(after_path)
        if dec_a is not None and dec_b is not None:
            wa, ha, ba = dec_a
            wb, hb, bb = dec_b
            if (wa, ha) == (wb, hb):
                width, height, rgb_a, rgb_b = wa, ha, ba, bb
                backend = "stdlib-png"

    if not backend:
        # Honest failure when pixel decoding is unavailable (never impersonate rgb_mae with file byte diffs,
        # and never silently report ok:true when --out was requested without producing a triptych!)
        b1 = before_path.read_bytes()
        b2 = after_path.read_bytes()
        n_min = min(len(b1), len(b2))
        n_max = max(len(b1), len(b2), 1)
        diff_bytes = sum(1 for i in range(n_min) if b1[i] != b2[i]) + (n_max - n_min)
        return (
            1,
            {
                "ok": False,
                "error_code": "pixel_decode_unsupported",
                "error": (
                    "Pixel diff requires Pillow for non-PNG or mismatched-dimension images "
                    "(cannot compute RGB MAE or render triptych without pixel decoding)"
                ),
                "before": str(before_path.resolve()),
                "after": str(after_path.resolve()),
                "out": None,
                "requested_out": str(out_path.expanduser().resolve()) if out_path is not None else None,
                "width": None,
                "height": None,
                "byte_equal": b1 == b2,
                "byte_diff_ratio": round(diff_bytes / float(n_max), 6),
                "backend": "unsupported",
                "pillow_unavailable": pil_image is None,
            },
        )

    total_pixels = width * height
    if total_pixels <= 0:
        return (1, {"ok": False, "error_code": "empty_image", "error": "Image has zero pixels"})

    total_abs = 0
    high_pixels = 0
    heat = bytearray(total_pixels * 3)
    for idx in range(0, total_pixels * 3, 3):
        dr = abs(rgb_a[idx] - rgb_b[idx])
        dg = abs(rgb_a[idx + 1] - rgb_b[idx + 1])
        db = abs(rgb_a[idx + 2] - rgb_b[idx + 2])
        total_abs += dr + dg + db
        px_mean = (dr + dg + db) / 3.0
        if px_mean > DIFF_HIGH_THRESHOLD:
            high_pixels += 1
        hr, hg, hb = _heatmap_rgb(int(round(px_mean)))
        heat[idx] = hr
        heat[idx + 1] = hg
        heat[idx + 2] = hb

    mae = total_abs / float(total_pixels * 3)
    high_ratio = high_pixels / float(total_pixels)

    saved_out: str | None = None
    if out_path is not None:
        dest = out_path.expanduser().resolve()
        if dest.is_symlink():
            return (1, {"ok": False, "error_code": "refused_symlink", "error": "Refusing to overwrite symlink output path"})
        triptych_w = width * 3
        triptych = bytearray(triptych_w * height * 3)
        row_bytes = width * 3
        for y in range(height):
            src_off = y * row_bytes
            dst_off = y * triptych_w * 3
            triptych[dst_off : dst_off + row_bytes] = rgb_a[src_off : src_off + row_bytes]
            triptych[dst_off + row_bytes : dst_off + 2 * row_bytes] = rgb_b[src_off : src_off + row_bytes]
            triptych[dst_off + 2 * row_bytes : dst_off + 3 * row_bytes] = heat[src_off : src_off + row_bytes]

        if pil_image is not None:
            dest.parent.mkdir(parents=True, exist_ok=True)
            trip_im = pil_image.frombytes("RGB", (triptych_w, height), bytes(triptych))
            trip_im.save(dest)
        else:
            _encode_png_rgb_stdlib(dest, triptych_w, height, triptych)
        saved_out = str(dest)

    return (
        0,
        {
            "ok": True,
            "before": str(before_path.resolve()),
            "after": str(after_path.resolve()),
            "out": saved_out,
            "width": width,
            "height": height,
            "resized": resized,
            "rgb_mae": round(mae, 4),
            "rgb_mae_norm": round(mae / 255.0, 6),
            "high_diff_ratio": round(high_ratio, 6),
            "threshold": DIFF_HIGH_THRESHOLD,
            "backend": backend,
        },
    )


def main_upload(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="vagaa-upload",
        description="Zero-dependency streaming binary uploader for vagaa-media (NEVER accepts --token in argv).",
    )
    parser.add_argument("file_path", help="Local media file path to upload")
    parser.add_argument("--private", action="store_true", help="Mark uploaded asset as private")
    parser.add_argument("--note", default="", help="Optional asset note")
    parser.add_argument("--tags", default="", help="Optional comma-separated tags")
    parser.add_argument("--id-only", action="store_true", help="Print only the resulting asset_id")
    parser.add_argument("--credentials-stdin", action="store_true", help="Read JSON {url, token} from stdin")
    parser.add_argument("--url", default="", help="Override gateway MCP URL")
    parser.add_argument("--cache-dir", default=None, help="Override HUD cache directory")
    parser.add_argument("--config-dir", default=None, help="Override credentials config directory")
    args = parser.parse_args(argv)

    rc, res = upload_file(
        Path(args.file_path).expanduser(),
        private=bool(args.private),
        note=args.note,
        tags=args.tags,
        credentials_stdin=bool(args.credentials_stdin),
        url_override=args.url,
        cache_dir=Path(args.cache_dir).expanduser() if args.cache_dir else None,
        config_dir=Path(args.config_dir).expanduser() if args.config_dir else None,
    )
    if args.id_only and rc == 0 and res.get("asset_id"):
        sys.stdout.write(f"{res['asset_id']}\n")
        sys.stdout.flush()
    else:
        _emit_json(res)
    return rc


def main_fetch(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="vagaa-fetch",
        description="Stream-download an asset by as-... or job_id and verify SHA-256 (NEVER accepts --token in argv).",
    )
    parser.add_argument("target", help="Asset ID (as-...) or job_id")
    parser.add_argument("--out", default=None, help="Destination file path")
    parser.add_argument("--credentials-stdin", action="store_true", help="Read JSON {url, token} from stdin")
    parser.add_argument("--url", default="", help="Override gateway MCP URL")
    parser.add_argument("--config-dir", default=None, help="Override credentials config directory")
    args = parser.parse_args(argv)

    rc, res = fetch_asset(
        args.target,
        out_path=Path(args.out).expanduser() if args.out else None,
        credentials_stdin=bool(args.credentials_stdin),
        url_override=args.url,
        config_dir=Path(args.config_dir).expanduser() if args.config_dir else None,
    )
    _emit_json(res)
    return rc


def main_diff(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="vagaa-diff",
        description="Compute RGB MAE / high-diff ratio and generate Before | After | 4x Heatmap triptych.",
    )
    parser.add_argument("before_path", help="Original image path")
    parser.add_argument("after_path", help="Edited image path")
    parser.add_argument("--out", default=None, help="Output triptych PNG path")
    args = parser.parse_args(argv)

    rc, res = diff_images(
        Path(args.before_path).expanduser(),
        Path(args.after_path).expanduser(),
        out_path=Path(args.out).expanduser() if args.out else None,
    )
    _emit_json(res)
    return rc
