"""Resolve licensed open-access copies and download bounded PDF files."""

from __future__ import annotations

import ipaddress
import json
import re
import socket
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from urllib.parse import quote, urljoin, urlsplit

import httpx

from .catalog import arxiv_source_pdf
from .sources import (ARXIV_OAI, USER_AGENT, SourceError, _read_metadata, _read_openalex, _safe_arxiv_pdf,
                      crossref_pdf_candidates, normalize_doi, read_arxiv_metadata)

MAX_PDF_BYTES = 25 * 1024 * 1024
OAI_NAMESPACES = {"oai": "http://www.openarchives.org/OAI/2.0/", "raw": "http://arxiv.org/OAI/arXivRaw/"}
OPEN_LICENSES = {"cc0", "cc-by", "cc-by-sa"}
UNPAYWALL_VERSIONS = {"submittedVersion", "acceptedVersion", "publishedVersion"}
EMAIL_PATTERN = re.compile(r"[^\s@]+@[^\s@]+\.[^\s@]+")


@dataclass(frozen=True)
class PdfResult:
    status: str
    source: str
    version: str
    license: str
    content: bytes | None = None
    detail: str = ""


@dataclass(frozen=True)
class PdfLocation:
    url: str
    version: str = ""
    license: str = ""


def _open_license(value: object) -> str:
    if not isinstance(value, str):
        return ""
    normalized = value.strip().lower()
    license_id = "-".join(normalized.split())
    if license_id in OPEN_LICENSES:
        return license_id
    try:
        url = urlsplit(normalized)
    except ValueError:
        return ""
    if url.scheme not in {"http", "https"} or url.netloc not in {"creativecommons.org", "www.creativecommons.org"}:
        return ""
    if re.fullmatch(r"/publicdomain/zero/1\.0/?", url.path):
        return "https://creativecommons.org/publicdomain/zero/1.0/"
    match = re.fullmatch(r"/licenses/(by|by-sa)/(1\.0|2\.0|2\.5|3\.0|4\.0)/?", url.path)
    if match:
        return f"https://creativecommons.org/licenses/{match[1]}/{match[2]}/"
    return ""


def _arxiv_license(base: str, version: str) -> str:
    _, raw = read_arxiv_metadata(ARXIV_OAI, {
        "verb": "GetRecord", "metadataPrefix": "arXivRaw", "identifier": f"oai:arXiv.org:{base}",
    })
    root = ET.fromstring(raw)
    record = root.find("./oai:GetRecord/oai:record/oai:metadata/raw:arXivRaw", OAI_NAMESPACES)
    if record is None or record.findtext("raw:id", namespaces=OAI_NAMESPACES) != base:
        return ""
    versions = [entry.get("version", "") for entry in record.findall("raw:version", OAI_NAMESPACES)]
    known = [entry for entry in versions if re.fullmatch(r"v[1-9]\d*", entry)]
    latest = max(known, key=lambda entry: int(entry[1:]), default="")
    # OAI exposes one license for the most recent version. Do not apply it to an older file.
    if version != latest:
        return ""
    return _open_license(record.findtext("raw:license", namespaces=OAI_NAMESPACES))


def _public_https_url(value: object) -> httpx.URL:
    if not isinstance(value, str) or not value or any(ord(char) < 32 for char in value):
        raise ValueError("PDF 来源链接无效")
    url = httpx.URL(value)
    if url.scheme != "https" or not url.host or url.username or url.password or url.port not in {None, 443}:
        raise ValueError("PDF 来源必须是公开 HTTPS 链接")
    return url


def _public_ip(host: str) -> str:
    answers = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    addresses = [ipaddress.ip_address(answer[4][0]) for answer in answers]
    if not addresses or any(not address.is_global or address.is_multicast for address in addresses):
        raise ValueError("PDF 来源地址不可访问")
    # IPv4 first for local networks without working IPv6. The TLS name remains the DNS hostname.
    return str(min(addresses, key=lambda address: address.version))


def _read_public_pdf(value: str, arxiv_id: str = "", *, probe: bool = False) -> tuple[str, bytes]:
    deadline = time.monotonic() + (12.0 if probe else 60.0)
    url = _public_https_url(value)
    for _ in range(5):
        if arxiv_id and not _safe_arxiv_pdf(str(url), arxiv_id):
            raise ValueError("arXiv PDF 链接跳转到了无法核对的版本")
        ip = _public_ip(url.host)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError("PDF 下载超时")
        headers = {"Host": url.host, "User-Agent": USER_AGENT}
        if probe:
            headers.update({"Range": "bytes=0-4", "Accept-Encoding": "identity"})
        # Pin this connection to the validated IP and validate the certificate against the URL hostname.
        with httpx.Client(trust_env=False, timeout=min(20.0, remaining)) as client:
            with client.stream("GET", url.copy_with(host=ip), headers=headers,
                               extensions={"sni_hostname": url.host}) as response:
                if response.is_redirect and response.headers.get("location"):
                    url = _public_https_url(urljoin(str(url), response.headers["location"]))
                    continue
                if not response.is_success:
                    raise ValueError(f"PDF 来源返回 HTTP {response.status_code}")
                content = bytearray()
                for chunk in response.iter_bytes(chunk_size=None if probe else 65_536):
                    if time.monotonic() > deadline:
                        raise ValueError("PDF 下载超时")
                    content.extend(chunk[:5 - len(content)] if probe else chunk)
                    if len(content) > MAX_PDF_BYTES:
                        raise ValueError("PDF 超过 25 MiB 限制")
                    if len(content) >= 5 and not content.startswith(b"%PDF-"):
                        raise ValueError("链接返回的内容不是 PDF")
                    if probe and len(content) == 5:
                        return str(url), bytes(content)
                if not content.startswith(b"%PDF-"):
                    raise ValueError("链接返回的内容不是 PDF")
                return str(url), bytes(content)
    raise ValueError("PDF 链接重定向次数过多")


def _arxiv_pdf(record: dict) -> PdfResult:
    base, version = record.get("arxiv_id", ""), record.get("arxiv_version", "")
    source = record.get("pdf_url") or record.get("url", "")
    if not base or not version:
        return PdfResult("link_only", source, version, "", detail="来源未给出可核对的 arXiv 版本")
    pdf_url = arxiv_source_pdf(record)
    if not pdf_url:
        return PdfResult("link_only", source, version, "", detail="来源未给出该版本的直接 PDF 链接")
    try:
        license_name = _arxiv_license(base, version)
    except (SourceError, ET.ParseError) as error:
        return PdfResult("failed", source, version, "", detail=f"无法核对 arXiv 许可：{error}")
    if not license_name:
        return PdfResult("link_only", source, version, "", detail="无法确认该版本有明确的开放许可")
    return _download(pdf_url, version, license_name, base + version)


def _download(source: str, version: str, license_name: str, arxiv_id: str = "") -> PdfResult:
    try:
        final_url, data = _read_public_pdf(source, arxiv_id)
    except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError) as error:
        detail = str(error) if isinstance(error, ValueError) else "PDF 来源无法访问"
        return PdfResult("failed", source, version, license_name, detail=detail)
    return PdfResult("downloaded", final_url, version, license_name, content=data)


def _https_link(value: object) -> str:
    try:
        return str(_public_https_url(value))
    except (ValueError, httpx.InvalidURL):
        return ""


def _parse_locations(record: dict, field: str, url_field: str) -> list[PdfLocation]:
    locations = [record.get("best_oa_location")]
    if isinstance(record.get(field), list):
        locations.extend(record[field])
    results = []
    for location in locations:
        if not isinstance(location, dict):
            continue
        url = _https_link(location.get(url_field))
        version = location.get("version")
        version = version if isinstance(version, str) and version in UNPAYWALL_VERSIONS else ""
        result = PdfLocation(url, version, _open_license(location.get("license")))
        if url and result not in results:
            results.append(result)
    return results


def _unpaywall_locations(doi: str, email: str) -> list[PdfLocation]:
    _, raw = _read_metadata(f"https://api.unpaywall.org/v2/{quote(doi, safe='/')}", {"email": email})
    record = json.loads(raw)
    if not isinstance(record, dict) or normalize_doi(record.get("doi")) != doi:
        raise ValueError("Unpaywall 查询返回无法核对的 DOI")
    return _parse_locations(record, "oa_locations", "url_for_pdf") if record.get("is_oa") is True else []


def _openalex_locations(doi: str) -> list[PdfLocation]:
    _, raw = _read_openalex({"select": "doi,best_oa_location,locations"}, doi=doi)
    record = json.loads(raw)
    if not isinstance(record, dict) or normalize_doi(record.get("doi")) != doi:
        raise ValueError("OpenAlex 查询返回无法核对的 DOI")
    # OpenAlex exposes multiple locations for a work, including non-open publisher locations.
    locations = record.get("locations")
    record["locations"] = ([item for item in locations if isinstance(item, dict) and item.get("is_oa") is True]
                           if isinstance(locations, list) else [])
    return _parse_locations(record, "locations", "pdf_url")


def _crossref_locations(record: dict, doi: str) -> list[PdfLocation]:
    candidates = list(record.get("pdf_candidates") or [])
    for field in (record.get("provenance") or {}).get("pdf_candidates", []):
        candidates.extend(field.get("value") or [])
    if not candidates:
        _, raw = _read_metadata(f"https://api.crossref.org/works/{quote(doi, safe='/')}", {})
        payload = json.loads(raw)
        data = payload.get("message") if isinstance(payload, dict) else None
        if not isinstance(data, dict) or normalize_doi(data.get("DOI")) != doi:
            raise ValueError("Crossref 查询返回无法核对的 DOI")
        candidates = crossref_pdf_candidates(data)
    return list(dict.fromkeys(PdfLocation(item["url"], item["version"]) for item in candidates))


def _europepmc_locations(record: dict) -> list[PdfLocation]:
    field = "europepmc_pdf_candidates"
    candidates = list(record.get(field) or [])
    for entry in (record.get("provenance") or {}).get(field, []):
        if entry.get("provider") == "europepmc":
            candidates.extend(entry["value"])
    return list(dict.fromkeys(
        PdfLocation(url, item["version"], _open_license(item.get("license")))
        for item in candidates
        if (url := _https_link(item.get("url"))) and httpx.URL(url).host in {"europepmc.org", "www.europepmc.org"}
        and item.get("version") in UNPAYWALL_VERSIONS
    ))


def _find_pdf(record: dict, doi: str, email: str, *, probe: bool) -> PdfResult:
    lookups = [("Europe PMC", lambda: _europepmc_locations(record))]
    if doi and EMAIL_PATTERN.fullmatch(email):
        lookups.append(("Unpaywall", lambda: _unpaywall_locations(doi, email)))
    if doi and probe:
        lookups.append(("Crossref", lambda: _crossref_locations(record, doi)))
    if doi:
        lookups.append(("OpenAlex", lambda: _openalex_locations(doi)))
    attempted = set()
    failure = None
    for name, lookup in lookups:
        try:
            locations = lookup()
        except (SourceError, ValueError) as error:
            if not isinstance(error, SourceError) or str(error) != "HTTP 404":
                failure = failure or PdfResult("failed", record.get("url", ""), "", "",
                                               detail=f"{name} 副本查询未能完成")
            continue
        for location in locations[:3]:
            if location.url in attempted or (not probe and not (location.license and location.version)):
                continue
            attempted.add(location.url)
            result = _probe(location) if probe else _download(location.url, location.version, location.license)
            if result.status != "failed":
                return result
            failure = result
    detail = "未找到可直接访问的 PDF" if probe else "未找到同时有可访问 PDF、明确版本和开放许可的副本"
    return failure or PdfResult("link_only", record.get("url", ""), "", "", detail=detail)


def _probe(location: PdfLocation, arxiv_id: str = "") -> PdfResult:
    try:
        url = str(_public_https_url(location.url))
        _read_public_pdf(url, arxiv_id, probe=True)
    except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError) as error:
        detail = str(error) if isinstance(error, ValueError) else "PDF 来源无法访问"
        return PdfResult("failed", "", location.version, location.license, detail=detail)
    return PdfResult("available", url, location.version, location.license,
                     detail="已核对原站返回 PDF 文件")


def resolve_pdf_link(record: dict, email: str = "") -> PdfResult:
    if source := arxiv_source_pdf(record):
        revision = record["arxiv_version"]
        return _probe(PdfLocation(source, revision), record["arxiv_id"] + revision)
    return _find_pdf(record, normalize_doi(record.get("doi")), email.strip(), probe=True)


def fetch_pdf(record: dict, email: str = "") -> PdfResult:
    if record.get("provider") == "arxiv":
        return _arxiv_pdf(record)
    return _find_pdf(record, normalize_doi(record.get("doi")), email.strip(), probe=False)
