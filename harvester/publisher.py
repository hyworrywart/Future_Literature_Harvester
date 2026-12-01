"""Read verifiable text exposed by public article pages."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from html.parser import HTMLParser
from urllib.parse import quote, urljoin

import httpx

from . import pdfs, sources
from .catalog import normalized_title

_OPAJ_HOST = "opaj.napstic.cn"
_OPAJ_PATH = re.compile(r"/periodicalArticle/[0-9]{12,24}")
_DOI_HOST = "doi.org"
_HTML_BYTES = 2 * 1024 * 1024
_TEXT_LIMIT = 2_200
_PASSAGE_LIMIT = 8
_VOID = set("area base br col embed hr img input link meta param source track wbr".split())
_HIDDEN_TAGS = set("aside button footer form iframe nav noscript script style svg template".split())
_HIDDEN_CLASSES = set(
    "hidden visually-hidden sr-only paywall article-paywall paywall-content locked login-form subscriber-only".split()
)
_HEADING = {"h1", "h2", "h3", "h4", "h5"}
_PARAGRAPH = {"p", "li", "td", "th", "caption", "blockquote"}
_ABSTRACT = re.compile(r"^(?:abstract\b|summary\b|摘\s*要|内容摘要)", re.I)
_BODY = re.compile(
    r"(?:\b(?:method(?:s|ology)?|sample|estimat\w*|identification|results?|robustness|"
    r"data|findings|discussion|conclusions?)\b|研究设计|数据来源|样本|实证|估计|识别|"
    r"稳健性|研究方法|计量|研究结果|研究结论)", re.I,
)


def _opaj_url(value: object) -> str | None:
    try:
        url = pdfs._public_https_url(value)
    except (ValueError, httpx.InvalidURL):
        return None
    if url.host == _OPAJ_HOST and _OPAJ_PATH.fullmatch(url.path):
        return f"https://{_OPAJ_HOST}{url.path}"
    return None


def publisher_url(version: dict) -> str | None:
    """Use a persisted official article link or resolve the exact version's DOI."""
    doi = sources.normalize_doi(version.get("doi"))
    if not doi or version.get("arxiv_id"):
        return None
    urls = [version.get("url")]
    for field_name in ("title", "doi"):
        urls.extend(item.get("url") for item in version.get("provenance", {}).get(field_name, []))
    return next((url for value in urls if (url := _opaj_url(value))), f"https://{_DOI_HOST}/{quote(doi, safe='/')}")


def _restricted_path(url: httpx.URL) -> bool:
    return bool(re.search(r"/(?:login|signin|sign-in|authenticate|oauth|captcha)(?:/|$)", url.path, re.I))


def _fetch_html(value: str) -> tuple[str, str]:
    url = pdfs._public_https_url(value)
    deadline = time.monotonic() + 15
    for _ in range(5):
        if _restricted_path(url):
            raise ValueError("文章页面需要登录或访问验证")
        ip = pdfs._public_ip(url.host)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError("文章页面请求超时")
        headers = {"Host": url.host, "User-Agent": sources.USER_AGENT, "Accept": "text/html, application/xhtml+xml"}
        # Each redirect has a new connection with its validated IP and original TLS hostname.
        with httpx.Client(trust_env=False) as client:
            with client.stream("GET", url.copy_with(host=ip), headers=headers,
                               extensions={"sni_hostname": url.host},
                               timeout=min(8, remaining)) as response:
                if ("1" in response.headers.get("tdm-reservation", "").replace(",", " ").split()
                        or _has_noai(response.headers.get("x-robots-tag", ""))):
                    raise ValueError("文章页面声明了自动文本提取保留")
                if response.is_redirect and (location := response.headers.get("location")):
                    url = pdfs._public_https_url(urljoin(str(url), location))
                    continue
                if not response.is_success:
                    raise ValueError(f"文章页面返回 HTTP {response.status_code}")
                content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                if content_type not in {"text/html", "application/xhtml+xml"}:
                    raise ValueError("论文链接没有返回可读的 HTML 文章页面")
                content = bytearray()
                for part in response.iter_bytes(chunk_size=65_536):
                    content.extend(part)
                    if len(content) > _HTML_BYTES or time.monotonic() > deadline:
                        raise ValueError("文章页面超出读取大小或时限")
                try:
                    return str(url), bytes(content).decode(response.encoding or "utf-8", errors="replace")
                except LookupError:
                    return str(url), bytes(content).decode("utf-8", errors="replace")
    raise ValueError("文章链接的重定向次数过多")


def _space(value: str) -> str:
    return " ".join(value.split())


def _has_noai(directives: str) -> bool:
    return "noai" in directives.lower().replace(",", " ").split()


@dataclass
class _Block:
    anchor: str
    forced_abstract: bool
    heading: list[str] = field(default_factory=list)
    body: list[str] = field(default_factory=list)


@dataclass
class _Frame:
    tag: str
    blocked: bool
    block: _Block | None = None
    named: str = ""
    parts: list[str] = field(default_factory=list)


class _Article(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[_Frame] = []
        self.blocks: list[_Block] = []
        self.meta: dict[str, list[str]] = {}
        self.named: dict[str, list[str]] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if len(self.stack) > 120:
            raise ValueError("文章页面结构超出读取限制")
        atom = {key: value or "" for key, value in attrs}
        tokens = set(atom.get("class", "").lower().split())
        blocked = (
            tag in _HIDDEN_TAGS or bool(tokens & _HIDDEN_CLASSES)
            or "hidden" in atom or atom.get("aria-hidden", "").lower() == "true"
            or bool(re.search(r"display\s*:\s*none|visibility\s*:\s*hidden", atom.get("style", ""), re.I))
            or bool(self.stack and self.stack[-1].blocked)
        )
        if tag == "meta" and not blocked and any(item.tag == "head" for item in self.stack):
            if key := (atom.get("name") or atom.get("property", "")).lower():
                self.meta.setdefault(key, []).append(_space(atom.get("content", "")))
        if tag in _VOID:
            if tag == "br":
                self.handle_data(" ")
            return

        anchor = atom.get("id", "")
        abstract = anchor.lower() in {"abstract", "abstracts", "abs", "abstractcn", "abstracten"} or bool(
            tokens & {"abstract", "abstracts", "article-abstract", "abstract-section", "c-article-section__abstract"}
        )
        block = None
        capture = abstract or tag == "section" or (tag == "div" and bool(tokens & {"section", "article-section"}))
        if not blocked and capture:
            block = _Block(anchor, abstract)
            self.blocks.append(block)
        named = ("title" if tag == "h1" else next(
            (key for key in ("doi", "periodical_name", "year_volume", "issue_text", "page_text") if key in tokens), ""
        ))
        self.stack.append(_Frame(tag, blocked, block, named))

    def handle_endtag(self, tag: str) -> None:
        for pos in range(len(self.stack) - 1, -1, -1):
            if self.stack[pos].tag != tag:
                continue
            for item in self.stack[pos:]:
                if item.named and (value := _space("".join(item.parts))):
                    self.named.setdefault(item.named, []).append(value)
            if tag in _PARAGRAPH:
                self.handle_data(" ")
            del self.stack[pos:]
            break

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag not in _VOID:
            self.handle_endtag(tag)

    def handle_data(self, data: str) -> None:
        if not self.stack or self.stack[-1].blocked:
            return
        for frame in self.stack:
            if frame.named:
                frame.parts.append(data)
        for i in range(len(self.stack) - 1, -1, -1):
            frame = self.stack[i]
            if frame.block is None:
                continue
            tags = {item.tag for item in self.stack[i:]}
            if tags & _HEADING:
                if not _space("".join(frame.block.body)):
                    frame.block.heading.append(data)
            elif (tags & _PARAGRAPH or frame.block.forced_abstract) and len(frame.block.body) < _TEXT_LIMIT:
                frame.block.body.append(data)
            break

    def public_text(self) -> bool:
        return "1" not in self.meta.get("tdm-reservation", []) and not any(
            _has_noai(value) for value in self.meta.get("robots", [])
        )

    def values(self, *keys: str) -> list[str]:
        return list(dict.fromkeys(value for key in keys for value in self.meta.get(key, []) if value))


def _article(value: str, fetcher) -> tuple[str, _Article]:
    final_url, html = (fetcher or _fetch_html)(value)
    final = pdfs._public_https_url(final_url)
    if _restricted_path(final):
        raise ValueError("文章页面需要登录或访问验证")
    if _opaj_url(value) and _opaj_url(value) != _opaj_url(final_url):
        raise ValueError("期刊平台链接发生尚未核对的跳转")
    if len(html.encode("utf-8")) > _HTML_BYTES:
        raise ValueError("文章页面超出读取大小限制")
    parsed = _Article()
    parsed.feed(html)
    parsed.close()
    if not parsed.public_text():
        raise ValueError("文章页面声明了自动文本提取保留")
    return str(final), parsed


def _validated_opaj_abstract(article: _Article) -> str:
    descriptions, graph = article.values("description"), article.values("og:description")
    if descriptions == graph and len(descriptions) == 1 and article.values("og:type")[-1:] == ["article"]:
        return descriptions[0]
    return ""


def _opaj_fields(article: _Article) -> tuple[str, str, str, list[str], int | None]:
    dois = set(filter(None, map(sources.normalize_doi, article.named.get("doi", []))))
    titles = list(dict.fromkeys(article.named.get("title", [])))
    venue = next(iter(article.named.get("periodical_name", [])), "")
    authors = re.split(r"\s*[;；]\s*", article.values("author")[-1]) if article.values("author") else []
    date = re.match(r"\d{4}", next(iter(article.named.get("year_volume", [])), ""))
    if len(dois) != 1 or len(titles) != 1:
        raise ValueError("国家科技期刊平台文章的题名或 DOI 无法核对")
    return dois.pop(), titles[0], venue, authors, int(date[0]) if date else None


def opaj_record(url: str, *, fetcher=None) -> dict:
    """Create a catalog sighting from an exact, independently verifiable OPAJ link."""
    url = _opaj_url(url)
    if not url:
        raise ValueError("需要国家科技期刊平台的单篇论文链接")
    url, article = _article(url, fetcher)
    doi, title, venue, authors, year = _opaj_fields(article)
    if not (venue and authors and year):
        raise ValueError("期刊平台未给出完整的单篇论文题录")
    return {
        "provider": "opaj", "source_id": doi, "url": url, "request_url": url, "doi": doi,
        "title": title, "abstract": _validated_opaj_abstract(article), "authors": authors,
        "venue": venue, "year": year, "date": str(year), "publication_dates": {"issue": str(year)},
        "kind": "published", "publication_type": "journal-article",
    }


def inspect_publisher(version: dict, *, fetcher=None) -> dict:
    """Read named public sections only after proving the page describes this catalog version."""
    url = publisher_url(version)
    result = {"version_id": version["id"], "source_url": url or "", "passages": []}
    if not url:
        return {**result, "status": "unavailable", "detail": "该版本缺少可核对的出版页面"}
    try:
        source_url, article = _article(url, fetcher)
        if _opaj_url(source_url):
            official_doi, official_title, *_ = _opaj_fields(article)
        else:
            dois = {doi for value in article.values("citation_doi", "dc.identifier", "dc.identifier.doi", "prism.doi")
                    if (doi := sources.normalize_doi(value))}
            official_doi = dois.pop() if len(dois) == 1 else ""
            titles = article.values("citation_title", "dc.title") or article.named.get("title", [])
            official_title = titles[0] if titles else ""
        if (official_doi != sources.normalize_doi(version.get("doi"))
                or not official_title or normalized_title(official_title) != normalized_title(version["title"])):
            raise ValueError("文章页面的 DOI 或题名与本版本不一致")
    except (ValueError, OSError, httpx.HTTPError, httpx.InvalidURL) as error:
        return {**result, "status": "unavailable", "detail":
                str(error) if isinstance(error, ValueError) else "无法访问出版页面"}
    result["source_url"] = source_url
    passages = result["passages"]
    # Prefer the platform's DOI-matched article abstract over keyword or classification blocks.
    is_opaj = bool(_opaj_url(source_url))
    if is_opaj and (abstract := _validated_opaj_abstract(article)):
        passages.append({"field": "abstract", "section": "摘要", "text": abstract[:_TEXT_LIMIT], "url": source_url})
    bare_url = source_url.split("#", 1)[0]
    for block in article.blocks:
        heading = _space("".join(block.heading)).strip()
        is_abstract = block.forced_abstract or bool(_ABSTRACT.search(heading))
        excerpt = _space("".join(block.body))[:_TEXT_LIMIT]
        if not excerpt or (is_abstract and (is_opaj or any(item["field"] == "abstract" for item in passages))):
            continue
        if not is_abstract and not _BODY.search(heading):
            continue
        link = f"{bare_url}#{quote(block.anchor, safe='')}" if block.anchor else bare_url
        passages.append({"field": "abstract" if is_abstract else "publisher",
                         "section": heading or "摘要", "text": excerpt, "url": link})
        if len(passages) == _PASSAGE_LIMIT:
            break
    if not passages:
        return {**result, "status": "unavailable", "detail": "出版页面未公开可核读的摘要或正文片段"}
    return {**result, "status": "read"}
