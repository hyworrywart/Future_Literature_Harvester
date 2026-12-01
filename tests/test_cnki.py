from contextlib import nullcontext
import json
from types import SimpleNamespace

import pytest
from playwright.sync_api import Error, TimeoutError

from harvester import cnki
from harvester.sources import SourceError


TITLE = "基于大语言模型的文献综述智能生成与循证研究"
GRID = f'''
<table class="result-table-list">
  <tbody>
    <tr>
      <td class="name">
        <a href="/kcms2/article/abstract?v=private-cookie&amp;language=CHS" class="fz14">
          基于大语言模型的<em>文献综述</em>智能生成与循证研究
        </a>
      </td>
      <td class="author"><a href="/kcms2/author/detail?v=private-author">宋梦鹏</a>; <a>白海燕</a></td>
      <td class="source"><a>数据分析与知识发现</a></td>
      <td class="date">2025-06-27</td>
      <td class="data">学术期刊</td>
      <td class="doi"><a href="https://doi.org/10.11925/infotech.2096-3467.2024.0628">DOI</a></td>
    </tr>
    <tr><td class="name"><a href="https://kns.cnki.net.evil.test/kcms2/article/abstract?v=x">冒充题录</a></td></tr>
  </tbody>
</table>'''.encode()


def test_cnki_grid_captures_fields_without_storing_session_urls():
    result = cnki._parse_response(GRID, "utf-8", 2025, 2025)
    record, = result.records
    assert result.request_url == cnki.GRID_URL
    assert result.next_cursor is None
    assert record["title"] == TITLE
    assert record["authors"] == ["宋梦鹏", "白海燕"]
    assert record["venue"] == "数据分析与知识发现"
    assert record["doi"] == "10.11925/infotech.2096-3467.2024.0628"
    assert record["year"] == 2025
    assert record["url"] == cnki.SEARCH_URL
    assert record["publication_type"] == "journal-article"
    assert record["source_id"].startswith("bibliography:")
    assert json.loads(result.raw) == {"provider": "cnki", "records": [record]}
    assert b"private-" not in result.raw
    assert not cnki._parse_response(GRID, "utf-8", 2023, 2024).records


def test_cnki_stable_article_links_only_retain_public_identifiers():
    markup = GRID.replace(b'href="/kcms2/article/abstract?v=private-cookie&amp;language=CHS"',
                          b'href="/kcms/detail/detail.aspx?dbcode=CJFD&amp;dbname=CJFD2025'
                          b'&amp;filename=XDTQ202506002&amp;session=private-section"')
    result = cnki._parse_response(markup, "utf-8", None, None)
    record, = result.records
    assert record["source_id"] == "CJFD:CJFD2025:XDTQ202506002"
    assert record["url"] == (cnki.ORIGIN +
                              "/kcms/detail/detail.aspx?dbcode=CJFD&dbname=CJFD2025&filename=XDTQ202506002")
    assert b"private-" not in result.raw


def test_cnki_fulltext_resolves_fresh_article_only_after_matching_the_saved_version():
    saved, = cnki._parse_response(GRID, "utf-8", None, None).records
    grid = cnki._read_grid(GRID.replace(b"private-cookie", b"fresh-address"), "utf-8")
    assert cnki._matched_article(grid, saved) == cnki.ORIGIN + "/kcms2/article/abstract?v=fresh-address&language=CHS"
    unrelated = {**saved, "source_id": "different", "doi": "", "authors": ["其他作者"]}
    with pytest.raises(SourceError, match="唯一核对"):
        cnki._matched_article(grid, unrelated)
    conflicting_doi = {**saved, "doi": "10.1234/other"}
    with pytest.raises(SourceError, match="唯一核对"):
        cnki._matched_article(grid, conflicting_doi)
    duplicate = GRID.replace(b"private-cookie", b"different-fresh-address")
    with pytest.raises(SourceError, match="唯一核对"):
        cnki._matched_article(cnki._read_grid(GRID + duplicate, "utf-8"), saved)


def test_cnki_locator_uses_one_title_search_and_stores_only_a_stable_article_address(monkeypatch):
    saved, = cnki._parse_response(GRID, "utf-8", None, None).records
    version = {**saved, "source_id": "other-index-id", "doi": ""}
    calls = []
    search = SimpleNamespace(fill=lambda text, **_: calls.append(("fill", text)),
                             press=lambda key, **_: calls.append(("press", key)))
    response = SimpleNamespace(status=200, ok=True, headers={"content-type": "text/html"},
                               body=lambda: GRID, request=SimpleNamespace(method="POST", url=cnki.GRID_URL))
    page = SimpleNamespace(url=cnki.SEARCH_URL, is_closed=lambda: False, close=lambda: calls.append(("close",)))

    def expect(predicate, **_):
        assert predicate(response)
        return nullcontext(SimpleNamespace(value=response))

    def goto(address, **_):
        calls.append(("goto", address))
        page.url = address
        return response

    page.expect_response = expect
    page.goto = goto
    page.evaluate = lambda script: {
        "filename": "1022025001.nh", "dbcode": "CMFD", "doi": "",
        "links": ["https://x.cnki.net/web/page/auth-check?dbcode=CMFD&tablename=CMFDTEMP"
                  "&filename=1022025001.nh&auth=private-check"],
    }
    browser = cnki._Browser()
    monkeypatch.setattr(browser, "_context", lambda: object())
    monkeypatch.setattr(browser, "_new_work_page", lambda context: page)
    monkeypatch.setattr(browser, "_prepare", lambda *_args, **_kwargs: search)
    monkeypatch.setattr(cnki, "_fulltext_interaction", lambda *_: None)
    monkeypatch.setattr(cnki, "_confirm_article", lambda _page, title, **_: calls.append(("confirm", title)))

    authority, request = browser.locate(version)
    assert calls == [("fill", TITLE), ("press", "Enter"),
                     ("goto", cnki.ORIGIN + "/kcms2/article/abstract?v=private-cookie&language=CHS"),
                     ("confirm", TITLE), ("close",)]
    assert request == cnki.GRID_URL
    assert authority["source_id"] == "CMFD:CMFDTEMP:1022025001.nh"
    assert authority["url"] == (cnki.ORIGIN + "/kcms/detail/detail.aspx?"
                                "dbcode=CMFD&dbname=CMFDTEMP&filename=1022025001.nh")
    assert authority["doi"] == saved["doi"]
    assert authority["authors"] == saved["authors"]
    assert authority["publication_dates"] == {"unspecified": saved["date"]}
    assert "private-" not in json.dumps(authority)


def test_cnki_locator_does_not_use_an_unrelated_article_link_or_any_transient_address():
    saved, = cnki._parse_response(GRID, "utf-8", None, None).records
    metadata = {
        "filename": "1022025001.nh", "dbcode": "CMFD", "doi": "",
        "links": ["https://x.cnki.net/web/page/auth-check?dbcode=CMFD&tablename=CMFDTEMP"
                  "&filename=unrelated.nh", "https://unknown.test/web/page/auth-check?dbcode=CMFD"
                  "&tablename=CMFDTEMP&filename=1022025001.nh"],
    }
    authority = cnki._located_record(saved, cnki.ORIGIN + "/kcms2/article/abstract?v=private", metadata)
    assert authority["url"] == ""
    assert authority["source_id"] == saved["source_id"]


def test_cnki_locator_preserves_the_interactive_tab_on_challenge(monkeypatch):
    saved, = cnki._parse_response(GRID, "utf-8", None, None).records
    browser = cnki._Browser()
    page = SimpleNamespace(goto=lambda *_args, **_kwargs: None, is_closed=lambda: False,
                           close=lambda: pytest.fail("verification tab must remain open"))
    monkeypatch.setattr(browser, "_context", lambda: object())
    monkeypatch.setattr(browser, "_new_work_page", lambda context: page)
    monkeypatch.setattr(browser, "_prepare", lambda *_args, **_kwargs: "search")
    monkeypatch.setattr(browser, "_find_article_record", lambda *_args, **_kwargs: (saved["url"], saved))
    monkeypatch.setattr(cnki, "_fulltext_interaction", lambda *_: "cnki_verification")

    with pytest.raises(SourceError) as error:
        browser.locate(saved)
    assert error.value.interaction == "cnki_verification"
    assert browser.fulltext_handoff is page


def test_cnki_rejects_caj_and_cleans_the_temporary_browser_download(tmp_path):
    path = tmp_path / "browser-download"
    path.write_bytes(b"CAJ example")
    item = SimpleNamespace(url="https://kns.cnki.net/download", path=lambda: path,
                           suggested_filename="paper.pdf", delete=path.unlink)
    with pytest.raises(SourceError, match="不是 PDF"):
        cnki._read_download(item)
    assert not path.exists()


def test_cnki_repositions_offscreen_chrome_for_manual_verification():
    calls = []

    def send(method, params=None):
        if method == "Browser.getWindowForTarget":
            return {"windowId": 42, "bounds": {"left": -282, "top": 160, "width": 178, "height": 169}}
        calls.append((method, params))

    session = SimpleNamespace(send=send, detach=lambda: calls.append("detach"))
    context = SimpleNamespace(new_cdp_session=lambda page: session)
    page = SimpleNamespace(context=context, bring_to_front=lambda: calls.append("front"))
    cnki._show_window(page)

    method, operation = calls[1]
    assert method == "Browser.setWindowBounds"
    assert operation["windowId"] == 42
    assert operation["bounds"]["left"] >= 0 and operation["bounds"]["width"] >= 640
    assert calls[2:] == ["detach", "front"]


@pytest.mark.parametrize(("markup", "interaction"), [
    ("<title>中国人民大学统一身份认证</title>", "cnki_login"),
    ("<title>安全验证</title>拖动下方拼图完成验证", "cnki_verification"),
    ("<title>Unexpected content</title>", None),
])
def test_cnki_identifies_blocked_lookup_without_treating_it_as_empty(markup, interaction):
    with pytest.raises(SourceError) as error:
        cnki._parse_response(markup.encode(), "utf-8", None, None)
    assert error.value.interaction == interaction
    assert not error.value.retryable


def test_cnki_empty_result_and_grid_route_require_expected_shape():
    assert not cnki._parse_response("<div>没有找到相关记录</div>".encode(), "utf-8", None, None).records
    assert not cnki._parse_response("<div>未检索到<span>相关文献</span></div>".encode(), "utf-8", None, None).records
    assert cnki._grid_request(SimpleNamespace(method="POST", url=cnki.GRID_URL))
    assert not cnki._grid_request(SimpleNamespace(method="GET", url=cnki.GRID_URL))
    assert not cnki._grid_request(SimpleNamespace(method="POST", url=cnki.GRID_URL.replace("https", "http")))
    assert not cnki._grid_request(SimpleNamespace(method="POST", url=cnki.GRID_URL.replace(".net", ".net.elsewhere")))


def test_cnki_try_later_page_is_distinct_from_an_empty_result():
    body = "<div>抱歉，<span>暂无数据</span>，请稍后重试。</div>".encode()
    with pytest.raises(SourceError, match="知网暂未提供题录") as error:
        cnki._parse_response(body, "utf-8", None, None)
    assert error.value.interaction is None
    assert not error.value.retryable


def test_cnki_detects_unreadable_title_rows_in_a_results_grid():
    body = b'<table class="result-table-list"><tr><td class="title"><a href="/unknown">Paper</a></td></tr></table>'
    with pytest.raises(SourceError, match="无法识别论文题名链接"):
        cnki._parse_response(body, "utf-8", None, None)


@pytest.mark.parametrize(("status", "headers", "interaction"), [
    (302, {"location": "/verify/home"}, "cnki_verification"),
    (429, {}, None),
])
def test_cnki_submits_once_without_following_redirects_or_retrying_limits(monkeypatch, status, headers, interaction):
    browser = cnki._Browser()
    calls = []

    def post(url, **kwargs):
        calls.append((url, kwargs))
        return SimpleNamespace(status=status, ok=False, headers=headers, dispose=lambda: calls.append("dispose"))

    page = type("Page", (), {"url": cnki.SEARCH_URL, "is_closed": lambda self: False,
                             "close": lambda self: None})()
    context = SimpleNamespace(pages=[], new_page=lambda: page, request=SimpleNamespace(post=post))
    monkeypatch.setattr(browser, "_context", lambda **_: context)
    monkeypatch.setattr(browser, "_new_work_page", lambda context: page)
    monkeypatch.setattr(browser, "_prepare", lambda page: None)
    monkeypatch.setattr(browser, "_capture", lambda page, search, query: (
        cnki.GRID_URL, {"content-type": "application/x-www-form-urlencoded"}, b"query=known"))
    with pytest.raises(SourceError) as error:
        browser.fetch(TITLE, None, None)
    assert error.value.interaction == interaction
    assert error.value.rate_limited == (status == 429)
    assert browser.manual_kind == interaction
    assert browser.manual_page is None
    request, disposed = calls
    assert request[0] == cnki.GRID_URL
    assert request[1]["max_redirects"] == request[1]["max_retries"] == 0
    assert disposed == "dispose"


@pytest.mark.parametrize("confirmed", [True, False])
def test_cnki_waits_for_visible_institution_after_loading_search(confirmed, monkeypatch):
    browser = cnki._Browser()
    observed = []

    def await_institution(**kwargs):
        observed.append(("institution", kwargs))
        if not confirmed:
            raise TimeoutError("institution did not render")

    search = SimpleNamespace(wait_for=lambda **kwargs: observed.append(("search", kwargs)))
    marker = SimpleNamespace(wait_for=await_institution)
    page = SimpleNamespace(url="about:blank", locator=lambda _: search,
                           on=lambda *_: None, remove_listener=lambda *_: None)

    def navigate(url, **kwargs):
        page.url = url
        observed.append(("navigate", kwargs))

    page.goto = navigate
    monkeypatch.setattr(cnki, "_institution", lambda page: marker)
    monkeypatch.setattr(cnki, "_blocking_challenge", lambda page: False)
    if confirmed:
        assert browser._prepare(page) is search
    else:
        with pytest.raises(SourceError) as error:
            browser._prepare(page)
        assert error.value.interaction == "cnki_unconfirmed"
    assert [step for step, _ in observed] == ["navigate", "search", "institution"]
    assert observed[-1][1]["state"] == "visible"
    assert observed[-1][1]["timeout"] > 0


def test_cnki_reuses_its_work_tab_and_retires_post_route_after_navigation(monkeypatch):
    browser = cnki._Browser()
    observed = []
    search = SimpleNamespace(is_visible=lambda: True)
    borrowed = type("BorrowedPage", (), {
        "url": cnki.SEARCH_URL,
        "locator": lambda self, selector: search,
        "is_closed": lambda self: False,
        "reload": lambda self, **kwargs: observed.append(("reload", kwargs["wait_until"])),
        "unroute": lambda self, url, handler: observed.append(("unroute", url, handler)),
        "close": lambda self: pytest.fail("borrowed tab must stay open"),
    })()
    browser.work_page = borrowed

    def submit(url, **kwargs):
        assert borrowed in browser.held_pages
        observed.append(("api", url))
        return SimpleNamespace(status=200, ok=True, headers={"content-type": "text/html"},
                               body=lambda: GRID, dispose=lambda: None)

    def capture(page, saved_search, query):
        assert (page, saved_search, query) == (borrowed, search, TITLE)
        browser.held_pages.add(page)
        return cnki.GRID_URL, {}, b"query=known"

    context = SimpleNamespace(request=SimpleNamespace(post=submit))
    monkeypatch.setattr(browser, "_context", lambda **_: context)
    monkeypatch.setattr(browser, "_new_work_page", lambda context: pytest.fail("reuse the existing work tab"))
    monkeypatch.setattr(browser, "_prepare", lambda page: search)
    monkeypatch.setattr(browser, "_capture", capture)
    assert browser.fetch(TITLE, None, None).records[0]["title"] == TITLE
    assert observed == [("api", cnki.GRID_URL), ("reload", "commit"),
                        ("unroute", "**/*", cnki._hold_form_posts)]
    assert not browser.held_pages
    assert browser.work_page is borrowed


def test_cnki_open_preserves_existing_authenticated_search_tab(monkeypatch):
    browser = cnki._Browser()
    opened = []
    page = SimpleNamespace(bring_to_front=lambda: opened.append("front"))
    context = SimpleNamespace(new_page=lambda: pytest.fail("an authenticated tab already exists"))
    browser.manual_kind = "cnki_unconfirmed"
    monkeypatch.setattr(browser, "_open_context", lambda: context)
    monkeypatch.setattr(browser, "_approved_page", lambda selected: page)
    monkeypatch.setattr(cnki, "_blocking_challenge", lambda selected: False)
    monkeypatch.setattr(cnki, "_show_window", lambda selected: selected.bring_to_front())

    assert browser.open() == {"status": "active"}
    assert opened == ["front"]
    assert browser.manual_kind is None


def test_cnki_open_checks_saved_profile_before_routing_to_login(monkeypatch):
    browser = cnki._Browser()
    observed = []
    page = type("NewPage", (), {"url": "about:blank", "bring_to_front": lambda self: observed.append("front")})()
    context = SimpleNamespace(pages=[], new_page=lambda: page)
    monkeypatch.setattr(browser, "_open_context", lambda: context)
    monkeypatch.setattr(browser, "_prepare", lambda page: observed.append("check existing session"))
    monkeypatch.setattr(cnki, "_show_window", lambda selected: selected.bring_to_front())

    assert browser.open() == {"status": "active"}
    assert observed == ["check existing session", "front"]


@pytest.fixture
def cold_session(monkeypatch, tmp_path):
    browser = cnki._Browser()
    profile = tmp_path / "profile"
    profile.mkdir()
    (profile / "profile-fixture").write_text("saved profile", encoding="utf-8")
    launches = []
    observed = []

    class Page:
        def __init__(self):
            self.url = "about:blank"
            self.closed = False

        def is_closed(self):
            return self.closed

        def close(self):
            self.closed = True

        def goto(self, url, **_):
            self.url = url
            observed.append(("navigate", url))

    def post(url, *, data, **_):
        observed.append(("post", url, data.decode()))
        return SimpleNamespace(status=200, ok=True, headers={"content-type": "text/html"},
                               body=lambda: GRID, dispose=lambda: None)

    def launch(path, *, channel, headless, args, **_):
        assert (profile / "profile-fixture").read_text(encoding="utf-8") == "saved profile"
        launches.append((path, channel, headless, args))
        observed.append(("launch",))
        callbacks = {}
        context = SimpleNamespace(browser=None, pages=[Page()], on=callbacks.__setitem__,
                                  request=SimpleNamespace(post=post))

        def create_page():
            page = Page()
            context.pages.append(page)
            return page

        context.new_page = create_page
        context.close = lambda: callbacks["close"](context)
        return context

    def work_tab(context):
        page = context.new_page()
        observed.append(("work_tab", page))
        return page

    def prepare(page):
        observed.append(("check", page))
        page.url = cnki.SEARCH_URL
        return page

    def capture(page, search, query):
        assert page is search
        return cnki.GRID_URL, {"content-type": "application/x-www-form-urlencoded"}, query.encode()

    driver = SimpleNamespace(chromium=SimpleNamespace(launch_persistent_context=launch), stop=lambda: None)
    monkeypatch.setattr("playwright.sync_api.sync_playwright", lambda: SimpleNamespace(start=lambda: driver))
    monkeypatch.setattr(cnki, "PROFILE", profile)
    monkeypatch.setattr(browser, "_is_approved", lambda tab: not tab.is_closed() and tab.url == cnki.SEARCH_URL)
    monkeypatch.setattr(browser, "_new_work_page", work_tab)
    monkeypatch.setattr(browser, "_prepare", prepare)
    monkeypatch.setattr(browser, "_capture", capture)
    monkeypatch.setattr(browser, "_before_search", lambda page: None)
    monkeypatch.setattr(cnki, "_hide_window", lambda context: observed.append(("hide", context)))
    monkeypatch.setattr(cnki, "_show_window", lambda page: observed.append(("show", page)))
    monkeypatch.setattr(cnki, "_fulltext_interaction", lambda page: cnki._url_interaction(page.url))
    monkeypatch.setattr(cnki, "_blocking_challenge", lambda page: cnki._url_interaction(page.url) == "cnki_verification")
    yield browser, profile, launches, observed
    browser.close()


@pytest.mark.parametrize(("platform", "visibility_flag"), [
    ("darwin", "--window-position=-3000,-3000"), ("linux", "--start-minimized"),
])
def test_cnki_first_search_starts_background_chrome_and_reuses_its_profile(
    cold_session, monkeypatch, platform, visibility_flag,
):
    browser, profile, launches, observed = cold_session
    monkeypatch.setattr(cnki, "sys", SimpleNamespace(platform=platform))
    for method in ("locate", "download"):
        with pytest.raises(SourceError, match="尚未打开或已关闭") as waiting:
            browser.run(method, {"title": TITLE})
        assert waiting.value.interaction == "cnki_browser"
    assert launches == []

    page = browser.run("fetch", TITLE, None, None)
    assert page.records[0]["title"] == TITLE
    context, work = browser.context, browser.work_page
    assert observed == [("launch",), ("work_tab", work), ("hide", context), ("check", work),
                        ("post", cnki.GRID_URL, TITLE)]
    directory, channel, headless, flags = launches[0]
    assert (directory, channel, headless) == (str(profile), "chrome", False)
    assert visibility_flag in flags

    second = "基于大语言模型的文献检索评估"
    assert browser.run("fetch", second, None, None).records[0]["title"] == TITLE
    assert browser.context is context and browser.work_page is work
    assert len(launches) == 1
    assert observed[-2:] == [("check", work), ("post", cnki.GRID_URL, second)]
    assert [event[0] for event in observed].count("hide") == 1

    context.close()
    assert browser.run("fetch", TITLE, None, None).records[0]["title"] == TITLE
    assert browser.context is not context
    assert launches[0] == launches[1]
    assert not any(event[0] == "show" for event in observed)


@pytest.mark.parametrize("kind", ["cnki_login", "cnki_verification"])
def test_cnki_cold_search_hands_login_or_verification_to_same_manual_chrome(cold_session, monkeypatch, kind):
    browser, _, launches, observed = cold_session
    prepare = browser._prepare
    requires_user = True

    def require_user(page):
        if requires_user:
            page.url = ("https://cas.ruc.edu.cn/" if kind == "cnki_login" else cnki.ORIGIN + "/verify/home")
            raise cnki._interaction(kind)
        return prepare(page)

    monkeypatch.setattr(browser, "_prepare", require_user)
    monkeypatch.setattr(cnki, "_visible_challenge", lambda page: requires_user)
    with pytest.raises(SourceError) as blocked:
        browser.run("fetch", TITLE, None, None)
    assert blocked.value.interaction == kind
    context = browser.context
    shown = [event[1] for event in observed if event[0] == "show"]
    if kind == "cnki_login":
        assert shown == []
        assert browser.open() == {"status": kind}
        assert browser.manual_page.url == cnki.PORTAL
    else:
        assert shown == [browser.fulltext_handoff]

    with pytest.raises(SourceError) as again:
        browser.run("fetch", TITLE, None, None)
    assert again.value.interaction == kind
    assert len([event for event in observed if event[0] == "show"]) == 1
    assert not any(event[0] == "post" for event in observed)
    assert browser.context is context and len(launches) == 1

    requires_user = False
    if kind == "cnki_login":
        browser.manual_page.url = cnki.SEARCH_URL
    assert browser.open() == {"status": "active"}
    assert browser.run("fetch", TITLE, None, None).records[0]["title"] == TITLE
    assert browser.context is context and len(launches) == 1
    assert [event for event in observed if event[0] == "post"] == [("post", cnki.GRID_URL, TITLE)]


def test_cnki_reports_actual_preflight_403_without_submitting_or_opening_a_window(monkeypatch):
    browser = cnki._Browser()
    calls = []
    callbacks = {}

    def navigate(url, **_):
        calls.append(url)
        callbacks["response"](SimpleNamespace(status=403, url=url, headers={},
                                              request=SimpleNamespace(is_navigation_request=lambda: True)))
        raise Error("net::ERR_HTTP_RESPONSE_CODE_FAILURE")

    page = type("DeniedPage", (), {"url": "about:blank", "goto": staticmethod(navigate),
                                  "is_closed": lambda self: False, "close": lambda self: None,
                                  "on": staticmethod(callbacks.__setitem__),
                                  "remove_listener": lambda self, event, handler: callbacks.pop(event)})()
    browser.context = SimpleNamespace(browser=None)
    monkeypatch.setattr(browser, "_new_work_page", lambda context: page)
    monkeypatch.setattr(browser, "open", lambda: pytest.fail("a bare 403 must not show Chrome"))
    with pytest.raises(SourceError, match="尚未提交题录 POST") as denied:
        browser.run("fetch", TITLE, None, None)
    assert denied.value.status_code == 403
    assert denied.value.request_url == cnki.SEARCH_URL
    assert denied.value.interaction is None
    assert calls == [cnki.SEARCH_URL]


def test_cnki_detects_an_explicit_challenge_in_a_forbidden_preflight_response():
    browser = cnki._Browser()
    callbacks = {}

    def navigate(url, **_):
        callbacks["response"](SimpleNamespace(
            status=403, url=url, headers={"content-type": "text/html"},
            body=lambda: "<title>安全验证</title>拖动下方拼图完成验证".encode(),
            request=SimpleNamespace(is_navigation_request=lambda: True),
        ))
        raise Error("net::ERR_HTTP_RESPONSE_CODE_FAILURE")

    page = SimpleNamespace(url="about:blank", goto=navigate, on=callbacks.__setitem__,
                           remove_listener=lambda event, handler: callbacks.pop(event))
    with pytest.raises(SourceError) as verification:
        browser._prepare(page)
    assert verification.value.interaction == "cnki_verification"


def test_cnki_reuses_manually_launched_window_with_an_inactive_work_tab():
    browser = cnki._Browser()
    browser.manual_page = anchor = SimpleNamespace(is_closed=lambda: False)
    tab = object()
    calls = []
    session = SimpleNamespace(send=lambda method, options: calls.append((method, options)),
                              detach=lambda: calls.append("detach"))

    def cdp(page):
        assert page is anchor
        return session

    context = SimpleNamespace(pages=[anchor], new_cdp_session=cdp,
                              expect_page=lambda **kwargs: nullcontext(SimpleNamespace(value=tab)),
                              new_page=lambda: pytest.fail("opening a foreground tab is forbidden"))
    assert browser._new_work_page(context) is tab
    assert calls == [("Target.createTarget", {"url": "about:blank", "background": True}), "detach"]


def test_cnki_open_button_does_not_select_the_automated_work_tab(monkeypatch):
    browser = cnki._Browser()
    manual = object()
    browser.work_page = work = object()
    browser.context = SimpleNamespace(browser=None, pages=[manual, work])
    monkeypatch.setattr(browser, "_is_approved", lambda page: True)
    monkeypatch.setattr(cnki, "_blocking_challenge", lambda page: False)
    shown = []
    monkeypatch.setattr(cnki, "_show_window", shown.append)

    assert browser.open() == {"status": "active"}
    assert shown == [manual]
    assert browser.work_page is work


def test_cnki_manual_verification_can_recheck_the_institution_page_after_completion(monkeypatch):
    browser = cnki._Browser()
    page = type("ManualPage", (), {"url": cnki.ORIGIN + "/verify/home", "is_closed": lambda self: False})()
    browser.context = SimpleNamespace(browser=None, pages=[page])
    browser.manual_page = page
    browser._pause("cnki_verification")
    visible = [True]
    calls = []
    monkeypatch.setattr(cnki, "_visible_challenge", lambda page: visible[0])
    monkeypatch.setattr(cnki, "_show_window", lambda page: calls.append("show"))

    def prepare(page):
        calls.append("recheck")
        page.url = cnki.SEARCH_URL

    monkeypatch.setattr(browser, "_prepare", prepare)
    assert browser.open() == {"status": "cnki_verification"}
    with pytest.raises(SourceError) as waiting:
        browser._context()
    assert waiting.value.interaction == "cnki_verification"
    assert calls == ["show"]

    visible[0] = False
    assert browser.open() == {"status": "active"}
    assert browser._context() is browser.context
    assert calls == ["show", "recheck", "show"]


@pytest.mark.parametrize(("call", "args"), [
    (cnki.fetch_page, (TITLE, None, None)),
    (cnki.locate_article, ({"title": TITLE},)),
    (cnki.download_pdf, ({"title": TITLE},)),
])
def test_cnki_public_operations_reveal_existing_challenge_once_and_remain_paused(monkeypatch, call, args):
    browser = cnki._Browser()
    page = type("VerifyPage", (), {"url": cnki.ORIGIN + "/verify/home", "is_closed": lambda self: False})()
    browser.context = SimpleNamespace(browser=None, pages=[page])
    operations = []
    error = cnki._interaction("cnki_verification")

    def prepare(*args, **kwargs):
        operations.append("prepare")
        raise error

    monkeypatch.setattr(cnki, "_Browser", lambda: browser)
    monkeypatch.setattr(browser, "_new_work_page", lambda context: page)
    monkeypatch.setattr(browser, "_prepare", prepare)
    monkeypatch.setattr(cnki, "_show_window", lambda tab: operations.append(("show", tab)))
    monkeypatch.setattr(cnki, "_worker", None)
    monkeypatch.setattr(cnki, "_browser", None)
    browser.context.close = lambda: None

    try:
        with pytest.raises(SourceError) as first:
            call(*args)
        assert first.value.interaction == "cnki_verification"
        assert first.value is error or first.value.__cause__ is error
        with pytest.raises(SourceError) as again:
            call(*args)
        assert again.value.interaction == "cnki_verification"
        assert operations == ["prepare", ("show", page)]
        assert browser.fulltext_handoff is page
    finally:
        cnki.close()


def test_cnki_uses_official_verification_page_if_post_carries_challenge_without_a_tab(monkeypatch):
    browser = cnki._Browser()
    page = type("NewPage", (), {"url": "about:blank", "is_closed": lambda self: False})()
    browser.context = SimpleNamespace(browser=None, pages=[page], new_page=lambda: page)
    operations = []

    def navigate(address, **kwargs):
        operations.append(("navigate", address))
        page.url = address

    page.goto = navigate
    monkeypatch.setattr(cnki, "_blocking_challenge", lambda page: False)
    monkeypatch.setattr(cnki, "_show_window", lambda page: operations.append("show"))
    browser._pause("cnki_verification")
    with pytest.raises(SourceError) as waiting:
        browser.run("fetch", TITLE, None, None)
    assert waiting.value.interaction == "cnki_verification"
    assert operations == [("navigate", cnki.ORIGIN + "/verify/home"), "show"]


@pytest.mark.parametrize("error", [cnki._interaction("cnki_login"), cnki._missing_browser(),
                                    SourceError("限流", status_code=429)])
def test_cnki_does_not_reveal_browser_for_other_outcomes(monkeypatch, error):
    browser = cnki._Browser()

    def fail(*args):
        raise error

    monkeypatch.setattr(browser, "fetch", fail)
    monkeypatch.setattr(browser, "open", lambda: pytest.fail("ordinary outcomes must not show Chrome"))
    with pytest.raises(SourceError) as original:
        browser.run("fetch", TITLE, None, None)
    assert original.value is error


def test_cnki_failed_verification_popup_keeps_the_original_error_and_does_not_retry(monkeypatch):
    browser = cnki._Browser()
    browser._pause("cnki_verification")
    attempts = []

    def open_browser():
        attempts.append("open")
        raise cnki._interaction("cnki_browser")

    monkeypatch.setattr(browser, "open", open_browser)
    for _ in range(2):
        with pytest.raises(SourceError) as waiting:
            browser.run("fetch", TITLE, None, None)
        assert waiting.value.interaction == "cnki_verification"
    assert attempts == ["open"]


def test_cnki_background_requests_share_interval_and_skip_wait_past_locator_deadline(monkeypatch):
    browser = cnki._Browser()
    clock = [100.0]
    sleeps = []
    page = object()

    def wait(seconds):
        sleeps.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr(cnki, "monotonic", lambda: clock[0])
    monkeypatch.setattr(cnki, "sleep", wait)
    monkeypatch.setattr(cnki, "_fulltext_interaction", lambda page: None)
    browser._before_search(page)
    assert browser.next_search_at == 108
    with pytest.raises(SourceError, match="等待请求间隔超时") as expired:
        browser._before_search(page, deadline=107.5)
    assert expired.value.status_code == 408
    assert sleeps == []
    browser._before_search(page, deadline=110)
    assert sleeps == [8]
    assert browser.next_search_at == 116


def test_cnki_does_not_submit_if_security_challenge_appears_while_waiting(monkeypatch):
    browser = cnki._Browser()
    browser.next_search_at = 104
    monkeypatch.setattr(cnki, "monotonic", lambda: 100)
    monkeypatch.setattr(cnki, "sleep", lambda _: None)
    monkeypatch.setattr(cnki, "_fulltext_interaction", lambda page: "cnki_verification")

    with pytest.raises(SourceError) as error:
        browser._before_search(object())
    assert error.value.interaction == "cnki_verification"
    assert browser.next_search_at == 104
