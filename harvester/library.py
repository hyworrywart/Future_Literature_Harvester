"""Support library handoffs and validate user-imported PDFs."""

import hashlib
from io import BytesIO
import re
from typing import Literal
from urllib.parse import parse_qs, urlencode, urlsplit

from pypdf import PasswordType, PdfReader

from .pdfs import MAX_PDF_BYTES

Provider = Literal["cnki", "wanfang"]
PendingStatus = Literal["pending", "needs_login", "unavailable"]

_CNKI_HOSTS = {"kns.cnki.net", "kns8.cnki.net", "kns8s.cnki.net"}
_CNKI_DETAIL_PATHS = {"/kcms/detail/detail.aspx", "/kcms2/article/abstract"}
_CNKI_RECORD_KEYS = ("dbcode", "dbname", "filename")
_CNKI_IDENTIFIER = re.compile(r"[a-zA-Z0-9_-]{1,80}")
_CNKI_FILENAME = re.compile(r"[a-zA-Z0-9_-]{1,80}(?:\.[a-zA-Z0-9]{1,8})?")


def cnki_record(version: dict) -> dict | None:
    provenance = version.get("provenance", {})
    entry = next((item for item in provenance.get("title", []) if item.get("provider") == "cnki"), None)
    if entry is None:
        return version if version.get("provider") == "cnki" else None
    source_id = entry["source_id"]
    record = {"id": version["id"], "provider": "cnki", "source_id": source_id, "url": entry["url"],
              "title": entry["value"]}
    for field in ("authors", "venue", "doi", "year"):
        record[field] = next((item["value"] for item in provenance.get(field, [])
                              if item.get("provider") == "cnki" and item.get("source_id") == source_id), None)
    return record


def cnki_detail_url(version: dict) -> str | None:
    """Find a bibliographic URL without retaining browser session parameters."""
    urls = [version.get("url")]
    verification = version.get("bibliographic_verification") or {}
    if verification.get("authority") == "cnki" and verification.get("identity_match"):
        urls.append(verification.get("url"))
    for field in ("title", "doi"):
        urls.extend(entry.get("url") for entry in version.get("provenance", {}).get(field, []))
    for value in urls:
        if not isinstance(value, str):
            continue
        try:
            url = urlsplit(value)
            if (url.scheme != "https" or url.netloc.lower() not in _CNKI_HOSTS
                    or url.path.lower() not in _CNKI_DETAIL_PATHS):
                continue
            query = parse_qs(url.query, max_num_fields=40)
        except ValueError:
            continue
        record = {key: query.get(key, []) for key in _CNKI_RECORD_KEYS}
        if all(len(values) == 1 and (_CNKI_FILENAME if key == "filename" else _CNKI_IDENTIFIER).fullmatch(values[0])
               for key, values in record.items()):
            return f"https://{url.netloc.lower()}{url.path}?{urlencode(record, doseq=True)}"
    return None


def open_pdf_reader(data: bytes) -> PdfReader:
    reader = PdfReader(BytesIO(data))
    if reader.is_encrypted and reader.decrypt("") == PasswordType.NOT_DECRYPTED:
        raise PermissionError("PDF 需要打开口令。请在原平台查看，或导入无需口令的版本。")
    return reader


def attachment_info(data: bytes, filename: str) -> dict:
    if not data.startswith(b"%PDF-"):
        raise ValueError("请选择实际下载的 PDF 文件。登录页面和 CAJ 文件无法导入。")

    try:
        page_count = len(open_pdf_reader(data).pages)
    except PermissionError as exc:
        raise ValueError(str(exc)) from exc
    except Exception as exc:
        raise ValueError("无法打开 PDF，请重新下载完整文件。") from exc
    if not page_count:
        raise ValueError("PDF 没有页面，请重新下载。")

    name = filename.replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(char for char in name if char.isprintable()).strip()
    if name.lower().endswith(".pdf"):
        name = name[:-4]
    return {
        "filename": f"{(name or 'library')[:160]}.pdf",
        "sha256": hashlib.sha256(data).hexdigest(),
        "page_count": page_count,
    }
