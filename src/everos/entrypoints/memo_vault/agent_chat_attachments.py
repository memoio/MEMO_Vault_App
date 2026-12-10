"""Lightweight local document parser for Agent Chat file attachments."""

from __future__ import annotations

import base64
import io
import re
import shutil
import struct
import subprocess
import tempfile
import uuid
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any

from bs4 import BeautifulSoup

MAX_ATTACHMENT_BYTES = 5 * 1024 * 1024  # 5 MiB
MAX_EXTRACTED_CHARS = 1800

TEXT_EXTENSIONS = {
    ".txt",
    ".md",
    ".markdown",
    ".json",
    ".csv",
    ".tsv",
    ".yaml",
    ".yml",
    ".toml",
    ".xml",
    ".log",
    ".ini",
    ".cfg",
    ".py",
    ".ts",
    ".tsx",
    ".js",
    ".jsx",
    ".java",
    ".go",
    ".rs",
    ".c",
    ".cpp",
    ".h",
    ".hpp",
    ".sql",
    ".sh",
    ".css",
}
HTML_EXTENSIONS = {".html", ".htm"}
DOCX_EXTENSIONS = {".docx"}
PDF_EXTENSIONS = {".pdf"}
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
IMAGE_MIME_BY_EXT = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}
IMAGE_EXT_BY_MIME = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
}
MAX_IMAGE_EDGE_PX = 1280

SUPPORTED_EXTENSIONS = (
    TEXT_EXTENSIONS | HTML_EXTENSIONS | DOCX_EXTENSIONS | PDF_EXTENSIONS | IMAGE_EXTENSIONS
)


class AttachmentParseError(ValueError):
    """Raised when an uploaded attachment is unsupported, too large, or unreadable."""

    def __init__(self, message: str, *, code: str = "INVALID_ATTACHMENT", status_code: int = 422) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code


def _extract_docx_text(raw: bytes) -> str:
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            if "word/document.xml" not in zf.namelist():
                raise AttachmentParseError("DOCX 文件缺少正文内容（word/document.xml）。")
            xml_bytes = zf.read("word/document.xml")
    except zipfile.BadZipFile as exc:
        raise AttachmentParseError("无法解析 DOCX 文件，文件可能已损坏。") from exc

    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        raise AttachmentParseError("DOCX 正文 XML 解析失败。") from exc

    paragraphs: list[str] = []
    for elem in root.iter():
        if elem.tag.endswith("}p") or elem.tag == "p":
            texts = [t.text for t in elem.iter() if (t.tag.endswith("}t") or t.tag == "t") and t.text]
            line = "".join(texts).strip()
            if line:
                paragraphs.append(line)
    return "\n".join(paragraphs)


def _extract_html_text(raw: bytes) -> str:
    decoded = raw.decode("utf-8", errors="replace")
    soup = BeautifulSoup(decoded, "html.parser")
    for tag in soup(["script", "style", "noscript", "svg"]):
        tag.decompose()
    lines = [line.strip() for line in soup.get_text("\n").splitlines() if line.strip()]
    return "\n".join(lines)


def _extract_pdf_text(raw: bytes) -> str:
    pdftotext = shutil.which("pdftotext")
    if pdftotext:
        with tempfile.NamedTemporaryFile(suffix=".pdf") as tmp:
            tmp.write(raw)
            tmp.flush()
            proc = subprocess.run(
                [pdftotext, tmp.name, "-"],
                capture_output=True,
                timeout=20,
                check=False,
            )
            if proc.returncode == 0:
                text = proc.stdout.decode("utf-8", errors="replace").strip()
                if text:
                    return text
    raise AttachmentParseError(
        "当前环境暂不支持解析此 PDF（或 PDF 为扫描图片），建议转为 .txt / .md / .docx 后上传。",
        code="PDF_UNSUPPORTED",
        status_code=422,
    )


def _detect_image_format(raw: bytes) -> tuple[str, int | None, int | None] | None:
    """Validate image magic bytes and extract (mime_type, width, height) without hard dependencies."""
    if len(raw) >= 24 and raw.startswith(b"\x89PNG\r\n\x1a\n") and raw[12:16] == b"IHDR":
        w, h = struct.unpack(">II", raw[16:24])
        return ("image/png", int(w), int(h))
    if len(raw) >= 10 and (raw.startswith(b"GIF87a") or raw.startswith(b"GIF89a")):
        w, h = struct.unpack("<HH", raw[6:10])
        return ("image/gif", int(w), int(h))
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return ("image/webp", None, None)
    if len(raw) >= 3 and raw.startswith(b"\xff\xd8\xff"):
        return ("image/jpeg", None, None)
    return None


def _parse_image_attachment(
    *,
    safe_name: str,
    ext: str,
    media_type: str,
    raw_bytes: bytes,
) -> dict[str, Any]:
    detected = _detect_image_format(raw_bytes)
    if detected is None:
        raise AttachmentParseError(
            "无法识别的图片内容，请上传有效的 PNG / JPG / WEBP / GIF 图片。",
            code="INVALID_IMAGE",
            status_code=422,
        )
    detected_mime, width, height = detected
    final_bytes = raw_bytes
    final_mime = detected_mime or IMAGE_MIME_BY_EXT.get(ext) or media_type or "image/png"

    # Optionally normalize/downscale oversized images when Pillow is available so vision tokens stay bounded.
    try:
        from PIL import Image  # type: ignore

        with Image.open(io.BytesIO(raw_bytes)) as img:
            width, height = img.size
            if max(width, height) > MAX_IMAGE_EDGE_PX:
                resized = img.copy()
                resized.thumbnail((MAX_IMAGE_EDGE_PX, MAX_IMAGE_EDGE_PX))
                width, height = resized.size
                buf = io.BytesIO()
                if final_mime == "image/png":
                    resized.save(buf, format="PNG", optimize=True)
                else:
                    if resized.mode not in ("RGB", "L"):
                        resized = resized.convert("RGB")
                    resized.save(buf, format="JPEG", quality=85)
                    final_mime = "image/jpeg"
                final_bytes = buf.getvalue()
    except Exception:
        pass

    data_url = f"data:{final_mime};base64,{base64.b64encode(final_bytes).decode('ascii')}"
    dim_part = f"{width}x{height}, " if width and height else ""
    description = f"[Image attachment: {safe_name} ({dim_part}{final_mime})]"

    return {
        "attachment_id": f"att_{uuid.uuid4().hex[:12]}",
        "filename": safe_name,
        "media_type": final_mime,
        "kind": "image",
        "size_bytes": len(raw_bytes),
        "width": width,
        "height": height,
        "image_data_url": data_url,
        "char_count": len(description),
        "original_char_count": len(description),
        "truncated": False,
        "content": description,
        "snippet": description,
    }


def parse_chat_attachment(
    *,
    filename: str,
    media_type: str,
    raw_bytes: bytes,
) -> dict[str, Any]:
    """Validate and extract readable text from a common document or image attachment."""
    safe_name = Path(filename or "attachment.txt").name.strip() or "attachment.txt"
    size_bytes = len(raw_bytes)
    if size_bytes == 0:
        raise AttachmentParseError("附件内容为空。", code="EMPTY_ATTACHMENT", status_code=422)
    if size_bytes > MAX_ATTACHMENT_BYTES:
        raise AttachmentParseError(
            "附件大小超过 5 MB 上限。", code="ATTACHMENT_TOO_LARGE", status_code=413
        )

    ext = Path(safe_name).suffix.lower()
    normalized_media = (media_type or "").split(";")[0].strip().lower()
    if ext not in SUPPORTED_EXTENSIONS:
        if normalized_media in IMAGE_EXT_BY_MIME:
            ext = IMAGE_EXT_BY_MIME[normalized_media]
        elif normalized_media.startswith("text/"):
            ext = ".txt"
        else:
            raise AttachmentParseError(
                f"暂不支持 {ext or media_type or '该格式'} 附件；支持图片（.png / .jpg / .webp / .gif）及 .txt / .md / .json / .csv / .html / .docx / .pdf 与常见代码文件。",
                code="UNSUPPORTED_ATTACHMENT_TYPE",
                status_code=415,
            )

    if ext in IMAGE_EXTENSIONS:
        return _parse_image_attachment(
            safe_name=safe_name,
            ext=ext,
            media_type=normalized_media,
            raw_bytes=raw_bytes,
        )

    if ext in DOCX_EXTENSIONS:
        extracted = _extract_docx_text(raw_bytes)
    elif ext in HTML_EXTENSIONS:
        extracted = _extract_html_text(raw_bytes)
    elif ext in PDF_EXTENSIONS:
        extracted = _extract_pdf_text(raw_bytes)
    else:
        try:
            extracted = raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            extracted = raw_bytes.decode("gb18030", errors="replace")

    cleaned = re.sub(r"\r\n?", "\n", extracted).strip()
    if not cleaned:
        raise AttachmentParseError("未能从附件中提取到可读文本。", code="EMPTY_ATTACHMENT", status_code=422)

    truncated = len(cleaned) > MAX_EXTRACTED_CHARS
    content = cleaned[:MAX_EXTRACTED_CHARS]
    snippet = re.sub(r"\s+", " ", content).strip()
    if len(snippet) > 200:
        snippet = snippet[:199].rstrip() + "…"

    return {
        "attachment_id": f"att_{uuid.uuid4().hex[:12]}",
        "filename": safe_name,
        "media_type": media_type or "application/octet-stream",
        "kind": "document",
        "size_bytes": size_bytes,
        "char_count": len(content),
        "original_char_count": len(cleaned),
        "truncated": truncated,
        "content": content,
        "snippet": snippet,
    }
