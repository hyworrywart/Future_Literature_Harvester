"""CNKI searches through a local, browser-owned institution session."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from hashlib import sha256
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import subprocess
import sys
from threading import Lock
from time import monotonic, sleep
from unicodedata import normalize
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

from .library import MAX_PDF_BYTES, cnki_detail_url
from .settings import CNKI_INTERACTIONS
from .sources import MAX_METADATA_BYTES, Page, SourceError, normalize_doi

ORIGIN = "https://kns.cnki.net"
SEARCH_URL = ORIGIN + "/kns8s/search"
GRID_URL = ORIGIN + "/kns8s/brief/grid"
PORTAL = "https://fsso.cnki.net/"
PROFILE = Path.home() / "Library/Application Support/LiteratureHarvester/CNKI Test Profile"
SEARCH_BOX = "#txt_search"
MIN_SEARCH_INTERVAL = 8
_HEADERS = {"accept", "accept-language", "content-type", "origin", "referer", "user-agent",
            "x-requested-with", "x-csrf-token", "x-xsrf-token"}
_VERIFICATION = re.compile(r"拖动下方拼图完成验证|安全验证|人机验证|WebShield", re.I)
_LOGIN = re.compile(r"统一身份认证|校外访问登录|请(?:先|重新)登录")
_EMPTY = re.compile(r"(?:没有找到|未找到|没有检索到|未检索到|暂无|无)(?:任何|相关|符合条件的)*"
                    r"(?:记录|文献|检索结果)|检索(?:结果为空|无结果)|(?:共|找到)0条")
_NO_DATA = re.compile(r"暂无数据[，,。]?请稍后重试")
_DATE = re.compile(r"(?<!\d)(\d{4})(?:[-/年](\d{1,2})(?:[-/月](\d{1,2}))?)?")
_PUBLICATION_TYPES = {"学术期刊": "journal-article", "期刊": "journal-article", "会议": "proceedings-article",
                      "博士": "dissertation", "硕士": "dissertation", "学位论文": "dissertation",
                      "报纸": "newspaper-article", "图书": "book"}
_ARTICLE_PATHS = {"/kcms2/article/abstract", "/kcms/detail/detail.aspx"}
_ARTICLE_HOSTS = {"kns.cnki.net", "kns8.cnki.net", "kns8s.cnki.net"}
_PDF_LABEL = re.compile(r"^(?:PDF\s*下载|下载\s*PDF)$", re.I)
_RECORD_ID = re.compile(r"[A-Za-z0-9_-]{1,80}")
_FILENAME = re.compile(r"[A-Za-z0-9_-]{1,80}(?:\.[A-Za-z0-9]{1,8})?")


@dataclass
class _Anchor:
    href: str
    parts: list[str] = field(default_factory=list)


@dataclass
class _Cell:
    parts: list[str] = field(default_factory=list)
    anchors: list[_Anchor] = field(default_factory=list)

    def text(self) -> str:
        return " ".join("".join(self.parts).split())


@dataclass
class _Row:
    cells: dict[str, _Cell] = field(default_factory=dict)
    record_urls: list[str] = field(default_factory=list)
    doi: str = ""


class _Grid(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows: list[_Row] = []
        self.row: _Row | None = None
        self.cell: _Cell | None = None
        self.anchor: _Anchor | None = None
        self.grid = False
        self.filter_tag: str | None = None
        self.visible: list[str] = []

    def handle_starttag(self, tag, attrs):
        if self.filter_tag:
            return
        if tag in {"script", "style"}:
            self.filter_tag = tag
            return
        values = dict(attrs)
        classes = (values.get("class") or "").split()
        if tag == "table" and "result-table-list" in classes:
            self.grid = True
        if tag == "tr":
            self.row = _Row(doi=normalize_doi(values.get("data-doi")))
        if self.row is None:
            return
        if tag == "td":
            self.cell = _Cell()
            self.row.cells.update((name, self.cell) for name in classes)
        if tag == "a" and self.cell is not None:
            self.anchor = _Anchor(values.get("href") or "")
            self.cell.anchors.append(self.anchor)
            self.row.doi = self.row.doi or normalize_doi(values.get("data-doi"))
            self.row.record_urls.append(self.anchor.href)
        if tag == "input":
            self.row.record_urls.append(values.get("data-url") or "")
            self.row.doi = self.row.doi or normalize_doi(values.get("data-doi"))

    def handle_endtag(self, tag):
        if self.filter_tag == tag:
            self.filter_tag = None
        elif self.filter_tag:
            return
        if tag == "a":
            self.anchor = None
        if tag == "td":
            self.cell = self.anchor = None
        if tag == "tr" and self.row is not None:
            self.rows.append(self.row)
            self.row = None
            self.cell = self.anchor = None

    def handle_data(self, data):
        if self.filter_tag:
            return
        self.visible.append(data)
        if self.cell is not None:
            self.cell.parts.append(data)
        if self.anchor is not None:
            self.anchor.parts.append(data)


def _article_url(href: str) -> str | None:
    try:
        address = urljoin(SEARCH_URL, href)
        parsed = urlsplit(address)
        if parsed.scheme == "https" and parsed.netloc in _ARTICLE_HOSTS and parsed.path.lower() in _ARTICLE_PATHS:
            return address
    except ValueError:
        pass
    return None


def _title_link(row: _Row) -> tuple[str, str] | None:
    name = row.cells.get("name") or row.cells.get("title")
    if name is None:
        return None
    for anchor in name.anchors:
        title = " ".join("".join(anchor.parts).split())
        if title and (address := _article_url(anchor.href)):
            return title, address
    return None


def _bibliography(row: _Row) -> dict | None:
    link = _title_link(row)
    if not link:
        return None
    title, _ = link

    author = row.cells.get("author")
    authors = [] if author is None else [part.strip() for part in re.split(r"[;；、]", author.text()) if part.strip()]
    if author is not None and author.anchors:
        authors = [" ".join("".join(anchor.parts).split()) for anchor in author.anchors if "".join(anchor.parts).strip()]
    authors = list(dict.fromkeys(authors))
    venue = row.cells.get("source", _Cell()).text()
    year = None
    date = ""
    match = _DATE.search(row.cells.get("date", _Cell()).text())
    if match:
        year = int(match[1])
        date = match[1]
        if match[2] and 1 <= int(match[2]) <= 12:
            date += f"-{int(match[2]):02d}"
            if match[3] and 1 <= int(match[3]) <= 31:
                date += f"-{int(match[3]):02d}"
    doi = row.doi or normalize_doi(row.cells.get("doi", _Cell()).text())
    for href in row.record_urls:
        if href.startswith("https://doi.org/"):
            doi = doi or normalize_doi(href)
    detail = None
    for href in row.record_urls:
        try:
            detail = cnki_detail_url({"url": urljoin(SEARCH_URL, href)})
        except ValueError:
            continue
        if detail:
            break
    if detail:
        params = parse_qs(urlsplit(detail).query)
        source_id = ":".join(params[key][0] for key in ("dbcode", "dbname", "filename"))
    else:
        metadata = json.dumps((title, authors, venue, date), ensure_ascii=False, separators=(",", ":"))
        source_id = "bibliography:" + sha256(metadata.encode()).hexdigest()[:32]
    database = row.cells.get("data", _Cell()).text()
    publication_type = next((kind for name, kind in _PUBLICATION_TYPES.items() if name in database), "")
    return {"provider": "cnki", "source_id": source_id, "url": detail or SEARCH_URL,
            "title": title, "authors": authors, "venue": venue, "year": year, "date": date,
            "doi": doi, "kind": "published", "publication_type": publication_type,
            "abstract": row.cells.get("abstract", _Cell()).text(), "related_dois": [], "pdf_url": ""}


def _interaction(kind: str) -> SourceError:
    messages = {
        "cnki_login": "人大知网机构会话不可用。请打开知网浏览器，选择中国人民大学并登录。",
        "cnki_unconfirmed": "知网检索页暂未显示中国人民大学机构标识。请在专用浏览器检查会话。",
        "cnki_verification": "知网要求安全验证。请在专用 Chrome 完成验证后再试。",
        "cnki_browser": "无法访问知网浏览器。请检查本机 Chrome。",
    }
    return SourceError(messages[kind], request_url=GRID_URL, interaction=kind)


def _missing_browser() -> SourceError:
    return SourceError("知网会话浏览器尚未打开或已关闭。请在工作台打开专用 Chrome 并保留窗口，然后重试。",
                       request_url=SEARCH_URL, interaction="cnki_browser")


def _parse_response(raw: bytes, charset: str, first: int | None, last: int | None) -> Page:
    parser = _read_grid(raw, charset)
    records = [record for row in parser.rows if (record := _bibliography(row))]
    if not records:
        visible = "".join("".join(parser.visible).split())
        if _VERIFICATION.search(visible):
            raise _interaction("cnki_verification")
        if _LOGIN.search(visible):
            raise _interaction("cnki_login")
        if _NO_DATA.search(visible):
            raise SourceError("知网暂未提供题录，页面提示「暂无数据，请稍后重试」", request_url=GRID_URL)
        if any("name" in row.cells or "title" in row.cells for row in parser.rows):
            raise SourceError("知网返回了题录行，但无法识别论文题名链接", request_url=GRID_URL)
        if not parser.grid and not _EMPTY.search(visible):
            raise SourceError("知网返回未识别的页面，无法确认检索结果", request_url=GRID_URL)
    records = [item for item in records if (first is None or item["year"] is not None and item["year"] >= first)
               and (last is None or item["year"] is not None and item["year"] <= last)]
    # Grid HTML contains transient URLs and request values. Only retain bibliographic fields.
    raw_safe = json.dumps({"provider": "cnki", "records": records}, ensure_ascii=False).encode()
    return Page(records=records, next_cursor=None, request_url=GRID_URL, raw=raw_safe)


def _read_grid(raw: bytes, charset: str) -> _Grid:
    if len(raw) > MAX_METADATA_BYTES:
        raise SourceError("知网题录响应超过大小限制", request_url=GRID_URL)
    parser = _Grid()
    parser.feed(raw.decode(charset, errors="replace"))
    parser.close()
    return parser


def _comparable(text: str) -> str:
    return "".join(normalize("NFKC", text).casefold().split())


def _matched_record(parser: _Grid, version: dict) -> tuple[str, dict]:
    matches, exact = {}, {}
    expected_doi = normalize_doi(version.get("doi"))
    for row in parser.rows:
        record = _bibliography(row)
        if not record or _comparable(record["title"]) != _comparable(version["title"]):
            continue
        _, address = _title_link(row)
        if record["doi"] and expected_doi and record["doi"] != expected_doi:
            continue
        if record["source_id"] == version.get("source_id") or (record["doi"] and record["doi"] == expected_doi):
            exact[address] = record
        if (version.get("authors") and record["authors"] == version["authors"]
                and version.get("venue") and _comparable(record["venue"]) == _comparable(version["venue"])
                and not (record["year"] and version.get("year") and record["year"] != version["year"])):
            matches[address] = record
    candidates = exact or matches
    if len(candidates) != 1:
        raise SourceError("未能从知网搜索结果中唯一核对这篇论文。", request_url=GRID_URL)
    return next(iter(candidates.items()))


def _matched_article(parser: _Grid, version: dict) -> str:
    return _matched_record(parser, version)[0]


def _timeout(limit: int, deadline: float | None) -> int:
    if deadline is None:
        return limit
    remaining = int((deadline - monotonic()) * 1000)
    if remaining <= 0:
        raise SourceError("知网题名补定位已到时限。", request_url=GRID_URL, status_code=408)
    return min(limit, remaining)


def _catalogue_id(dbcode: str, filename: str, links: list[str]) -> str:
    """Extract only identifiers that agree with the opened article's own record."""
    if not (_RECORD_ID.fullmatch(dbcode) and _FILENAME.fullmatch(filename)):
        return ""
    tables = set()
    for link in links:
        try:
            url = urlsplit(link)
            if (url.scheme, url.netloc, url.path) != ("https", "x.cnki.net", "/web/page/auth-check"):
                continue
            fields = parse_qs(url.query, max_num_fields=20)
        except ValueError:
            continue
        if fields.get("dbcode") != [dbcode] or fields.get("filename") != [filename]:
            continue
        table = fields.get("tablename", [])
        if len(table) == 1 and _RECORD_ID.fullmatch(table[0]):
            tables.add(table[0])
    return ":".join((dbcode, next(iter(tables)), filename)) if len(tables) == 1 else ""


def _located_record(record: dict, page_url: str, metadata: dict) -> dict:
    stable = cnki_detail_url({"url": page_url}) or cnki_detail_url(record)
    source_id = _catalogue_id(metadata["dbcode"], metadata["filename"], metadata["links"])
    if not stable and source_id:
        dbcode, dbname, filename = source_id.split(":")
        query = urlencode({"dbcode": dbcode, "dbname": dbname, "filename": filename})
        stable = f"{ORIGIN}/kcms/detail/detail.aspx?{query}"
    detail_doi = normalize_doi(metadata["doi"])
    if detail_doi and record["doi"] and detail_doi != record["doi"]:
        raise SourceError("知网详情页与检索结果的 DOI 不一致。", request_url=GRID_URL)
    date = record["date"]
    return {"provider": "cnki", "url": stable or "", "source_id": source_id or record["source_id"],
            "title": record["title"], "authors": record["authors"], "venue": record["venue"],
            "doi": detail_doi or record["doi"], "kind": record["kind"],
            "publication_dates": {"unspecified": date} if date else {}}


def _grid_request(request) -> bool:
    url = urlsplit(request.url)
    return (request.method == "POST" and url.scheme == "https" and url.netloc == "kns.cnki.net"
            and url.path.lower() == "/kns8s/brief/grid")


def _url_interaction(url: str) -> str | None:
    parts = urlsplit(url)
    if parts.netloc == "kns.cnki.net" and parts.path.startswith("/verify"):
        return "cnki_verification"
    if parts.netloc in {"cas.ruc.edu.cn", "fsso.cnki.net", "login.cnki.net", "ecp.cnki.net", "ecpbeta.cnki.net"}:
        return "cnki_login"
    return None


def _is_search_page(page) -> bool:
    url = urlsplit(page.url)
    return (url.scheme, url.netloc, url.path) == ("https", "kns.cnki.net", "/kns8s/search")


def _institution(page):
    return page.get_by_text("中国人民大学", exact=False).filter(visible=True).first


def _hold_form_posts(route):
    if route.request.method == "POST":
        route.abort()
    else:
        route.continue_()


def _visible_challenge(page) -> bool:
    return page.get_by_text("拖动下方拼图完成验证", exact=True).filter(visible=True).count() > 0


def _blocking_challenge(page, action=None) -> bool:
    from playwright.sync_api import TimeoutError

    if not _visible_challenge(page):
        return False
    if action is None:
        action = page.locator(SEARCH_BOX)
    try:
        action.click(trial=True, timeout=1200)
    except TimeoutError:
        return True
    return False


def _pdf_control(page):
    link = page.locator("#pdfDown:visible").or_(page.get_by_role("link", name=_PDF_LABEL))
    return link.or_(page.get_by_role("button", name=_PDF_LABEL)).first


def _confirm_article(page, title: str, *, deadline: float | None = None) -> None:
    from playwright.sync_api import TimeoutError

    try:
        page.wait_for_function("""expected => {
            const comparable = text => text.normalize('NFKC').toLowerCase().replace(/\\s+/gu, '');
            const nodes = document.querySelectorAll(
                'h1, h2, .wx-tit, .wxTitle, meta[name="citation_title"], meta[property="og:title"]');
            const values = Array.from(nodes, node => node.content || node.innerText || node.textContent || '');
            values.push(document.title.replace(/\\s*[-–|｜]\\s*(?:中国知网|CNKI)\\s*$/iu, ''));
            return values.some(value => comparable(value) === comparable(expected));
        }""", arg=title, timeout=_timeout(8_000, deadline))
    except TimeoutError:
        if kind := _fulltext_interaction(page):
            raise _interaction(kind) from None
        visible_title = " ".join(page.title().split())[:120]
        context = f"当前页标题为「{visible_title}」。" if visible_title else "当前页没有标题。"
        raise SourceError(f"知网详情页题名与已保存的版本未能核对。{context}请在官方页面查看。") from None


def _fulltext_interaction(page, response=None) -> str | None:
    if kind := _url_interaction(page.url):
        return kind
    if response is not None:
        if response.status == 401:
            return "cnki_login"
        if location := response.headers.get("location"):
            if kind := _url_interaction(urljoin(response.url, location)):
                return kind
    if _blocking_challenge(page, None if _is_search_page(page) else _pdf_control(page)):
        return "cnki_verification"
    prompt = page.get_by_text(re.compile(r"^请(?:先|重新)登录(?:后(?:下载|阅读|访问))?[！!。]?$"))
    if prompt.filter(visible=True).count():
        return "cnki_login"
    return None


def _set_chrome_visibility(context, *, visible: bool) -> None:
    if sys.platform != "darwin" or (browser := getattr(context, "browser", None)) is None:
        return
    from playwright.sync_api import Error

    try:
        session = browser.new_browser_cdp_session()
        try:
            processes = session.send("SystemInfo.getProcessInfo")["processInfo"]
        finally:
            session.detach()
        pid = next((item["id"] for item in processes if item["type"] == "browser"), None)
        if pid is None:
            return
        script = '''ObjC.import("AppKit");
function run(argv) {
  const app = $.NSRunningApplication.runningApplicationWithProcessIdentifier(Number(argv[0]));
  if (argv[1] === "hide") app.hide;
  else if (app.hidden) { app.unhide; app.activateWithOptions(0); }
}'''
        subprocess.run(["/usr/bin/osascript", "-l", "JavaScript", "-e", script, str(pid), "show" if visible else "hide"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3)
    except (Error, OSError, subprocess.TimeoutExpired):
        # CDP window positioning and the existing manual session control remain available.
        pass


def _hide_window(context) -> None:
    _set_chrome_visibility(context, visible=False)


def _show_window(page) -> None:
    from playwright.sync_api import Error

    _set_chrome_visibility(page.context, visible=True)
    try:
        session = page.context.new_cdp_session(page)
        try:
            window = session.send("Browser.getWindowForTarget")
            window_id, bounds = window["windowId"], window["bounds"]
            if bounds.get("windowState") == "minimized":
                session.send("Browser.setWindowBounds", {"windowId": window_id, "bounds": {"windowState": "normal"}})
            if (bounds.get("left", 0) < 0 or bounds.get("top", 0) < 0
                    or bounds.get("width", 0) < 640 or bounds.get("height", 0) < 480):
                session.send("Browser.setWindowBounds", {"windowId": window_id, "bounds": {"windowState": "normal"}})
                session.send("Browser.setWindowBounds", {
                    "windowId": window_id, "bounds": {"left": 90, "top": 80, "width": 1100, "height": 760},
                })
        finally:
            session.detach()
    except Error:
        pass
    page.bring_to_front()


def _read_download(download) -> tuple[bytes, str]:
    address = urlsplit(download.url.removeprefix("blob:"))
    host = address.hostname or ""
    if address.scheme != "https" or not (host == "cnki.net" or host.endswith(".cnki.net")):
        download.cancel()
        raise SourceError("知网下载跳转到了未识别的站点，请在官方页面核对。")
    try:
        with download.path().open("rb") as file:
            data = file.read(MAX_PDF_BYTES + 1)
    finally:
        download.delete()
    if len(data) > MAX_PDF_BYTES:
        raise SourceError("知网 PDF 超过本地附件 25 MiB 上限。")
    if not data.startswith(b"%PDF-"):
        raise SourceError("知网返回的文件不是 PDF，可能是 CAJ 或访问提示。")
    return data, download.suggested_filename


class _Browser:
    def __init__(self):
        self.driver = None
        self.context = None
        self.manual_page = None
        self.manual_kind = None
        self.manual_started = False
        self.verification_prompted = False
        self.fulltext_handoff = None
        self.held_pages = set()
        self.work_page = None
        self.next_search_at = 0.0

    def _interactive_blocker(self):
        if self.manual_kind is None or not self.manual_started:
            return self.manual_kind
        if (page := self.fulltext_handoff) is not None and not page.is_closed():
            if kind := _fulltext_interaction(page):
                return kind
            if _article_url(page.url):
                return None
        if (page := self.manual_page) is not None and self._is_approved(page):
            return "cnki_verification" if _blocking_challenge(page) else None
        return self.manual_kind

    def _pause(self, kind):
        self.manual_kind = kind
        self.manual_started = False
        self.verification_prompted = False

    def run(self, method, *args):
        try:
            return getattr(self, method)(*args)
        except SourceError as error:
            if method != "open" and error.interaction == "cnki_verification" and not self.verification_prompted:
                self._reveal_verification()
            raise

    def _reveal_verification(self):
        self.verification_prompted = True
        self.manual_kind = "cnki_verification"
        try:
            self.open()
        except (SourceError, ImportError, OSError):
            # Keep the original interaction and leave recovery to the explicit browser control.
            self.manual_kind = "cnki_verification"

    def _connected(self):
        return self.context is not None and (self.context.browser is None or self.context.browser.is_connected())

    def _context(self, *, start_if_missing: bool = False):
        if not self._connected():
            if self.manual_kind == "cnki_verification":
                raise _interaction(self.manual_kind)
            if not start_if_missing:
                raise _missing_browser()
            if self.manual_kind:
                raise _interaction(self.manual_kind)
            self._open_context(background=True)
        if kind := self._interactive_blocker():
            raise _interaction(kind)
        self.manual_kind = self.fulltext_handoff = None
        return self.context

    def _open_context(self, *, background: bool = False):
        from playwright.sync_api import Error, sync_playwright

        if self._connected():
            return self.context
        pending = self.manual_kind
        self.close()
        PROFILE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        PROFILE.mkdir(mode=0o700, exist_ok=True)
        PROFILE.chmod(0o700)
        self.driver = sync_playwright().start()
        args = ["--no-first-run", "--no-default-browser-check"]
        if background:
            args.append("--window-position=-3000,-3000" if sys.platform == "darwin" else "--start-minimized")
        try:
            self.context = self.driver.chromium.launch_persistent_context(
                str(PROFILE), channel="chrome", headless=False, timeout=12_000, service_workers="block",
                ignore_default_args=["--use-mock-keychain", "--password-store=basic"],
                args=args,
            )
        except Error:
            self.close()
            raise _interaction("cnki_browser") from None

        def closed(_context):
            if self.context is _context:
                self.context = None

        self.context.on("close", closed)
        self.manual_kind = pending
        return self.context

    def _new_work_page(self, context):
        anchor = next((page for page in reversed(context.pages) if not page.is_closed()), None)
        if anchor is None:
            raise _missing_browser()
        session = context.new_cdp_session(anchor)
        try:
            with context.expect_page(timeout=5_000) as created:
                session.send("Target.createTarget", {"url": "about:blank", "background": True})
            return created.value
        finally:
            session.detach()

    def _before_search(self, page, *, deadline: float | None = None):
        _timeout(1, deadline)
        delay = self.next_search_at - monotonic()
        if delay > 0:
            if deadline is not None and self.next_search_at >= deadline:
                raise SourceError("知网题名补定位等待请求间隔超时。", request_url=GRID_URL, status_code=408)
            sleep(delay)
            _timeout(1, deadline)
            if kind := _fulltext_interaction(page):
                raise _interaction(kind)
        self.next_search_at = monotonic() + MIN_SEARCH_INTERVAL

    def _prepare(self, page, *, deadline: float | None = None):
        from playwright.sync_api import Error, TimeoutError

        if not _is_search_page(page):
            refusal = None

            def observe(response):
                nonlocal refusal
                if response.status == 403 and response.url == SEARCH_URL and response.request.is_navigation_request():
                    refusal = response

            page.on("response", observe)
            try:
                page.goto(SEARCH_URL, wait_until="domcontentloaded", timeout=_timeout(14_000, deadline))
            except Error:
                if kind := _url_interaction(page.url):
                    raise _interaction(kind) from None
                if refusal is None:
                    raise
            finally:
                page.remove_listener("response", observe)
            if refusal is not None:
                if location := refusal.headers.get("location"):
                    if kind := _url_interaction(urljoin(SEARCH_URL, location)):
                        raise _interaction(kind)
                content_type = refusal.headers.get("content-type", "").lower()
                if "html" in content_type:
                    charset = "gb18030" if re.search(r"charset\s*=\s*[\"']?gb", content_type) else "utf-8"
                    try:
                        _parse_response(refusal.body(), charset, None, None)
                    except SourceError as error:
                        if error.interaction:
                            raise
                    except Error:
                        pass
                raise SourceError("知网检索页返回 HTTP 403，尚未提交题录 POST。",
                                  request_url=SEARCH_URL, status_code=403)
        if kind := _url_interaction(page.url):
            raise _interaction(kind)
        if not _is_search_page(page):
            raise SourceError("知网检索页跳转到了未识别的页面", request_url=GRID_URL)
        search = page.locator(SEARCH_BOX)
        try:
            search.wait_for(state="visible", timeout=_timeout(4_000, deadline))
        except TimeoutError:
            if kind := _url_interaction(page.url):
                raise _interaction(kind) from None
            content = page.locator("body").inner_text(timeout=_timeout(3_000, deadline))
            if _VERIFICATION.search(content):
                raise _interaction("cnki_verification") from None
            if _LOGIN.search(content):
                raise _interaction("cnki_login") from None
            raise SourceError("知网检索页面未显示预期的检索框", request_url=GRID_URL) from None
        if _blocking_challenge(page):
            raise _interaction("cnki_verification")
        try:
            _institution(page).wait_for(state="visible", timeout=_timeout(7_000, deadline))
        except TimeoutError:
            if kind := _url_interaction(page.url):
                raise _interaction(kind) from None
            if _blocking_challenge(page):
                raise _interaction("cnki_verification") from None
            raise _interaction("cnki_unconfirmed") from None
        if not _is_search_page(page):
            raise _interaction(_url_interaction(page.url) or "cnki_unconfirmed")
        return search

    def _is_approved(self, page):
        return (_is_search_page(page) and not page.is_closed() and page not in self.held_pages
                and page.locator(SEARCH_BOX).is_visible() and _institution(page).is_visible())

    def _approved_page(self, context):
        return next((page for page in reversed(context.pages)
                     if page is not self.work_page and self._is_approved(page)), None)

    def _capture(self, page, search, query: str):
        from playwright.sync_api import TimeoutError

        # The vendor form builds the request, but only the context API sends the grid POST.
        page.route("**/*", _hold_form_posts)
        self.held_pages.add(page)
        search.fill(query, timeout=4_000)
        try:
            with page.expect_event("requestfailed", predicate=_grid_request, timeout=8_000) as captured:
                search.press("Enter", timeout=4_000)
        except TimeoutError:
            if kind := _url_interaction(page.url):
                raise _interaction(kind) from None
            if _blocking_challenge(page):
                raise _interaction("cnki_verification") from None
            raise SourceError("知网表单未生成预期的题录 POST，工作台未发送请求。",
                              request_url=SEARCH_URL) from None
        request = captured.value
        data = request.post_data_buffer
        if not data or len(data) > 128_000:
            raise SourceError("知网表单生成了无效的检索请求", request_url=GRID_URL)
        headers = {name: value for name, value in request.headers.items() if name in _HEADERS}
        if "user-agent" not in headers:
            headers["user-agent"] = page.evaluate("navigator.userAgent")
        return request.url, headers, data

    def _release_form(self, page):
        if page in self.held_pages:
            page.unroute("**/*", _hold_form_posts)
            self.held_pages.discard(page)

    def _retire_form(self, page):
        from playwright.sync_api import Error

        if page not in self.held_pages:
            return
        try:
            # Retire the form document before removing the route. Its group POST can be delayed.
            if _is_search_page(page) or _url_interaction(page.url):
                page.reload(wait_until="commit", timeout=6_000)
            else:
                page.goto(SEARCH_URL, wait_until="commit", timeout=6_000)
            self._release_form(page)
        except Error:
            # Keep intercepting the old document until the user opens a new one for recovery.
            pass

    def fetch(self, query: str, first: int | None, last: int | None) -> Page:
        from playwright.sync_api import Error

        page = None
        created = False
        try:
            starting = not self._connected()
            context = self._context(start_if_missing=True)
            page = self.work_page
            if page is None or page.is_closed() or page in self.held_pages:
                try:
                    page = self._new_work_page(context)
                finally:
                    if starting:
                        _hide_window(context)
                created = True
            search = self._prepare(page)
            url, headers, data = self._capture(page, search, query)
            self._before_search(page)
            response = context.request.post(url, headers=headers, data=data, max_redirects=0,
                                            max_retries=0, timeout=15_000, fail_on_status_code=False)
            try:
                location = response.headers.get("location")
                if 300 <= response.status < 400 and location and (kind := _url_interaction(urljoin(url, location))):
                    raise _interaction(kind)
                if response.status == 401:
                    raise _interaction("cnki_login")
                if response.status == 429:
                    raise SourceError("知网限制了检索频率，本次请求未重试", request_url=GRID_URL, rate_limited=True)
                content_type = response.headers.get("content-type", "").lower()
                if "html" not in content_type:
                    raise SourceError(f"知网返回了非题录响应（HTTP {response.status}）", request_url=GRID_URL)
                charset = "gb18030" if re.search(r"charset\s*=\s*[\"']?gb", content_type) else "utf-8"
                try:
                    result = _parse_response(response.body(), charset, first, last)
                except SourceError as error:
                    if response.ok or error.interaction:
                        raise
                    raise SourceError(f"知网检索失败（HTTP {response.status}）", request_url=GRID_URL) from None
                if not response.ok:
                    raise SourceError(f"知网检索失败（HTTP {response.status}）", request_url=GRID_URL)
                self.work_page = page
                self.manual_kind = None
                return result
            finally:
                response.dispose()
        except SourceError as error:
            if page is not None and error.interaction in CNKI_INTERACTIONS and error.interaction != "cnki_browser":
                self._pause(error.interaction)
                if error.interaction == "cnki_verification" and not page.is_closed() and (
                    _url_interaction(page.url) == "cnki_verification" or page not in self.held_pages
                ):
                    self.fulltext_handoff = page
                    if self.work_page is page:
                        self.work_page = None
            raise
        except Error:
            raise _interaction("cnki_browser") from None
        finally:
            if page is not None and page is not self.fulltext_handoff:
                try:
                    if page.is_closed():
                        self.held_pages.discard(page)
                    elif created and page is not self.work_page:
                        page.close()
                        self.held_pages.discard(page)
                    else:
                        self._retire_form(page)
                except Error:
                    pass

    def _find_article_record(self, page, search, version: dict, *,
                             deadline: float | None = None) -> tuple[str, dict]:
        from playwright.sync_api import TimeoutError

        search.fill(version["title"], timeout=_timeout(4_000, deadline))
        self._before_search(page, deadline=deadline)
        with page.expect_response(lambda response: _grid_request(response.request),
                                  timeout=_timeout(12_000, deadline)) as received:
            search.press("Enter", timeout=_timeout(4_000, deadline))
        response = received.value
        if kind := _fulltext_interaction(page, response):
            raise _interaction(kind)
        if response.status == 429:
            raise SourceError("知网限制了本次检索频率，请稍后再试。", request_url=GRID_URL,
                              status_code=429, rate_limited=True)
        content_type = response.headers.get("content-type", "").lower()
        try:
            raw = response.body()
        except TimeoutError:
            raise SourceError("知网未返回可核对的结果页，请打开官方页面查看。") from None
        charset = "gb18030" if re.search(r"charset\s*=\s*[\"']?gb", content_type) else "utf-8"
        _parse_response(raw, charset, None, None)
        if not response.ok or "html" not in content_type:
            raise SourceError("知网未返回可核对的结果页，请打开官方页面查看。")
        return _matched_record(_read_grid(raw, charset), version)

    def _find_article(self, page, search, version: dict) -> str:
        return self._find_article_record(page, search, version)[0]

    def locate(self, version: dict, deadline: float | None = None) -> tuple[dict, str]:
        """Resolve a single saved title through the institution's normal search form."""
        from playwright.sync_api import Error, TimeoutError

        page = None
        handoff = False
        try:
            _timeout(1, deadline)
            context = self._context()
            page = self._new_work_page(context)
            search = self._prepare(page, deadline=deadline)
            address, record = self._find_article_record(page, search, version, deadline=deadline)
            response = page.goto(address, referer=SEARCH_URL, wait_until="domcontentloaded",
                                 timeout=_timeout(14_000, deadline))
            if kind := _fulltext_interaction(page, response):
                raise _interaction(kind)
            if not response or not response.ok or not _article_url(page.url):
                raise SourceError("知网未打开可核对的论文详情。", request_url=GRID_URL)
            _confirm_article(page, version["title"], deadline=deadline)
            metadata = page.evaluate("""() => {
                const value = name => document.querySelector(
                    'input[name="' + name + '"],input[id="' + name + '"]')?.value || '';
                return {dbcode: value('paramdbcode'), filename: value('param-filename'),
                    doi: document.querySelector('meta[name="citation_doi"]')?.content || '',
                    links: Array.from(document.querySelectorAll(
                        'a[href^="https://x.cnki.net/web/page/auth-check?"]'), link => link.href)};
            }""")
            return _located_record(record, page.url, metadata), GRID_URL
        except (SourceError, TimeoutError) as error:
            kind = error.interaction if isinstance(error, SourceError) else None
            if isinstance(error, TimeoutError) and page is not None:
                kind = _fulltext_interaction(page)
            if page is not None and kind in CNKI_INTERACTIONS and kind != "cnki_browser":
                self.fulltext_handoff = page
                self._pause(kind)
                handoff = True
            if isinstance(error, SourceError):
                raise
            if kind:
                raise _interaction(kind) from None
            raise SourceError("等待知网补定位超时。", request_url=GRID_URL, status_code=408) from None
        except Error:
            raise _interaction("cnki_browser") from None
        finally:
            if page is not None and not handoff and not page.is_closed():
                page.close()

    def download(self, version: dict) -> tuple[bytes, str]:
        from playwright.sync_api import Error, TimeoutError

        page = None
        handoff = False
        stage = "检查机构会话"
        try:
            context = self._context()
            page = self._new_work_page(context)
            search = self._prepare(page)
            stage = "查找论文"
            address = cnki_detail_url(version) or self._find_article(page, search, version)
            stage = "打开论文详情"
            response = page.goto(address, referer=SEARCH_URL, wait_until="domcontentloaded", timeout=14_000)
            if kind := _fulltext_interaction(page, response):
                raise _interaction(kind)
            if not response or not response.ok or not _article_url(page.url):
                raise SourceError("知网未打开可核对的论文详情，可以从官方页面查看。")
            _confirm_article(page, version["title"])
            stage = "获取 PDF"
            control = _pdf_control(page)
            try:
                control.wait_for(state="visible", timeout=5_000)
            except TimeoutError:
                if kind := _fulltext_interaction(page):
                    raise _interaction(kind) from None
                raise SourceError("知网详情页没有可用的 PDF 下载按钮，请在官方页面核对馆藏权限和格式。") from None
            try:
                with page.expect_download(timeout=13_000) as received:
                    control.click(timeout=5_000)
                return _read_download(received.value)
            except TimeoutError:
                for opened in reversed(context.pages):
                    if (opened == page or opened.opener() == page) and (kind := _fulltext_interaction(opened)):
                        if opened != page:
                            page.close()
                            page = opened
                        raise _interaction(kind) from None
                raise SourceError("点击知网下载后未收到 PDF，可能需要在官方页面继续确认。") from None
        except SourceError as error:
            if (page is not None and error.interaction in CNKI_INTERACTIONS
                    and error.interaction != "cnki_browser"):
                self.fulltext_handoff = page
                self._pause(error.interaction)
                handoff = True
            if error.interaction:
                raise SourceError(f"{stage}时遇到提示。{error}", request_url=error.request_url,
                                  status_code=error.status_code, interaction=error.interaction) from error
            raise
        except TimeoutError:
            if page is not None and (kind := _fulltext_interaction(page)):
                self.fulltext_handoff = page
                self._pause(kind)
                handoff = True
                raise _interaction(kind) from None
            raise SourceError("等待知网页面超时，请从官方页面核对。") from None
        except Error:
            raise _interaction("cnki_browser") from None
        finally:
            if page is not None and not handoff and not page.is_closed():
                page.close()

    def open(self) -> dict:
        from playwright.sync_api import Error

        try:
            context = self._open_context()
            already_opened = self.manual_started
            self.manual_started = True
            if (page := self.fulltext_handoff) is not None and not page.is_closed():
                if kind := _fulltext_interaction(page):
                    if page in self.held_pages and _url_interaction(page.url) == "cnki_verification":
                        self._release_form(page)
                    if not (already_opened and kind == "cnki_verification"
                            and _url_interaction(page.url) == kind and not _visible_challenge(page)):
                        _show_window(page)
                        return {"status": kind}
                    self.manual_page = page
                elif _article_url(page.url):
                    self.manual_kind = self.fulltext_handoff = None
                    _show_window(page)
                    return {"status": "active"}
                self.fulltext_handoff = None
            approved = self._approved_page(context)
            freshly_approved = (already_opened and self.manual_page is not None
                                and self._is_approved(self.manual_page))
            if approved is not None and (self.manual_kind in {None, "cnki_unconfirmed"} or freshly_approved):
                self.manual_page = approved
                if not _blocking_challenge(approved):
                    self.manual_kind = None
                    _show_window(approved)
                    return {"status": "active"}
                self.manual_kind = "cnki_verification"
            page = self.manual_page
            if page is None or page.is_closed():
                page = self.manual_page = context.new_page()
            kind = _url_interaction(page.url)
            if self.manual_kind in {None, "cnki_unconfirmed"} and kind is None:
                self._retire_form(page)
                try:
                    self._prepare(page)
                except SourceError as error:
                    if error.interaction is None:
                        raise
                    self.manual_kind = error.interaction
                else:
                    self.manual_kind = None
                    _show_window(page)
                    return {"status": "active"}
                kind = _url_interaction(page.url)
            if self.manual_kind == "cnki_verification" or kind == "cnki_verification":
                self.manual_kind = "cnki_verification"
                if kind == "cnki_verification":
                    if page in self.held_pages:
                        page.reload(wait_until="commit", timeout=10_000)
                    elif already_opened and not _visible_challenge(page):
                        try:
                            self._prepare(page)
                        except SourceError as error:
                            if error.interaction is None:
                                raise
                            self.manual_kind = error.interaction
                        else:
                            self.manual_kind = None
                            _show_window(page)
                            return {"status": "active"}
                elif page in self.held_pages or not _blocking_challenge(page):
                    page.goto(ORIGIN + "/verify/home", wait_until="commit", timeout=10_000)
            elif kind == "cnki_login":
                if urlsplit(page.url).hostname != urlsplit(PORTAL).hostname:
                    self.manual_kind = "cnki_login"
                if page in self.held_pages:
                    page.reload(wait_until="commit", timeout=10_000)
            else:
                page.goto(PORTAL, wait_until="commit", timeout=10_000)
            self._release_form(page)
            _show_window(page)
        except Error:
            raise _interaction("cnki_browser") from None
        return {"status": self.manual_kind or "cnki_unconfirmed"}

    def close(self):
        if self.driver is None and self.context is None:
            return
        from playwright.sync_api import Error

        try:
            if self.context is not None:
                self.context.close()
        except Error:
            pass
        finally:
            self.context = self.manual_page = self.manual_kind = self.fulltext_handoff = self.work_page = None
            self.manual_started = False
            self.held_pages.clear()
            if self.driver is not None:
                try:
                    self.driver.stop()
                finally:
                    self.driver = None


_LOCK = Lock()
_worker: ThreadPoolExecutor | None = None
_browser: _Browser | None = None


def _submit(method: str, *args):
    global _worker, _browser
    with _LOCK:
        if _worker is None:
            _worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="cnki-session")
            _browser = _Browser()
        try:
            future = _worker.submit(_browser.run, method, *args)
        except RuntimeError:
            raise _interaction("cnki_browser") from None
    try:
        return future.result()
    except (ImportError, OSError):
        raise _interaction("cnki_browser") from None


def fetch_page(query: str, start_year: int | None, end_year: int | None, cursor: str | None = None) -> Page:
    if cursor is not None:
        raise SourceError("知网机构检索仅支持一页题录", request_url=GRID_URL)
    return _submit("fetch", query, start_year, end_year)


def open_session() -> dict:
    return _submit("open")


def download_pdf(version: dict) -> tuple[bytes, str]:
    return _submit("download", version)


def locate_article(version: dict, *, deadline: float | None = None) -> tuple[dict, str]:
    return _submit("locate", version, deadline)


def close() -> None:
    global _worker, _browser
    with _LOCK:
        if _worker is not None:
            try:
                _worker.submit(_browser.close).result()
            finally:
                _worker.shutdown()
                _worker = _browser = None
