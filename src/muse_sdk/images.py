"""Image inputs for a turn.

Accepted forms per image: a filesystem path (str/Path), raw bytes, an
http(s) URL, a data: URI, or a dict {"data": bytes|base64, "mime": ...} /
{"url": ...} / {"path": ...}. Each is normalized to (bytes, mime,
filename), uploaded to the Muse workspace, and referenced in the prompt
the way the web/phone clients reference uploads:

    [image:<mime> workspace/user/files/<name>]

with matching payload metadata attachments (shape confirmed from real
history payloads). The upload transport itself lives in client.py
(``MuseClient.upload_image``) because it needs the authenticated HTTP
session.
"""
from __future__ import annotations

import base64
import dataclasses
import mimetypes
import os


@dataclasses.dataclass
class ImageInput:
    data: bytes
    mime: str
    filename: str


def _sniff_mime(data):
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


_EXT = {"image/png": ".png", "image/jpeg": ".jpg", "image/gif": ".gif",
        "image/webp": ".webp"}


def normalize_image(image, fetch_url=None):
    """Normalize one image spec to ImageInput. fetch_url(url)->(bytes,mime)."""
    if isinstance(image, ImageInput):
        return image
    if isinstance(image, (bytes, bytearray)):
        data = bytes(image)
        mime = _sniff_mime(data) or "image/png"
        return ImageInput(data, mime, "image" + _EXT.get(mime, ".png"))
    if isinstance(image, dict):
        if image.get("url"):
            return normalize_image(image["url"], fetch_url)
        if image.get("path"):
            return normalize_image(image["path"], fetch_url)
        data = image.get("data")
        if isinstance(data, str):
            data = base64.b64decode(data)
        if data is None:
            raise ValueError(f"image dict needs data/url/path: {image!r}")
        mime = image.get("mime") or _sniff_mime(bytes(data)) or "image/png"
        return ImageInput(bytes(data), mime,
                          image.get("filename") or "image" + _EXT.get(mime, ".png"))
    if isinstance(image, (str, os.PathLike)):
        s = str(image)
        if s.startswith("data:"):
            head, _, b64 = s.partition(",")
            mime = head[5:].split(";")[0] or "image/png"
            return ImageInput(base64.b64decode(b64), mime,
                              "image" + _EXT.get(mime, ".png"))
        if s.startswith(("http://", "https://")):
            if fetch_url is None:
                raise ValueError("URL images need a fetcher")
            data, mime = fetch_url(s)
            mime = mime or _sniff_mime(data) or "image/png"
            return ImageInput(data, mime, "image" + _EXT.get(mime, ".png"))
        with open(s, "rb") as f:
            data = f.read()
        mime = (mimetypes.guess_type(s)[0] or _sniff_mime(data)
                or "image/png")
        return ImageInput(data, mime, os.path.basename(s))
    raise ValueError(f"unsupported image spec: {image!r}")


def image_placeholder(mime, workspace_path):
    return f"[image:{mime} {workspace_path}]"
