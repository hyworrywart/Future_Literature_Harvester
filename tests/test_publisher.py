import pytest

from harvester.research_pdf import inspect_publisher, opaj_record, publisher_url


DOI = "10.1234/example.2026.17"
TITLE = "Computing Hubs and City Innovation"
PUBLISHER = "https://journals.example.org/article/17"
OPAJ = "https://opaj.napstic.cn/periodicalArticle/0120261001234567"


def _version(**changes):
    return {"id": "version", "title": TITLE, "doi": DOI, **changes}


def _publisher_html(*, extra_meta="", doi=DOI, title=TITLE):
    return f"""<html><head>
      <meta name="citation_title" content="{title}">
      <meta name="citation_doi" content="{doi}">{extra_meta}</head>
      <body><section id="article">
        <section id="abstract"><h2>Abstract</h2>
          <p>The policy changes <em>city-level</em> patent shares.</p>
          <p aria-hidden="true">This hidden text is not visible to a reader.</p>
        </section>
        <section id="results"><h2>Baseline results</h2>
          <p>Table 2 shows a positive effect on the share of invention patents.</p>
          <div class="paywall"><p>Unpublished paid result.</p></div>
          <script>Embedded private full text.</script>
        </section>
        <section id="recommendations"><h2>Related articles</h2>
          <p>Another paper is not evidence for this article.</p>
        </section>
      </section></body></html>"""


def _opaj_html(*, different_graph_description=False):
    abstract = "本文使用城市层面的面板数据，报告了发明专利占比的变化。"
    graph = "不匹配的网页描述。" if different_graph_description else abstract
    return f"""<html><head>
      <meta name="author" content="istic">
      <meta name="author" content="杜青松;代嘉璇">
      <meta name="og:type" content="website">
      <meta name="og:type" content="article">
      <meta name="description" content="{abstract}">
      <meta name="og:description" content="{graph}"></head>
      <body><h1>{TITLE}</h1><div class="paper_identity">
      <span class="doi">DOI:{DOI}</span><span class="periodical_name">统计与决策</span>
      <span class="year_volume">2026，Vol.42</span></div>
      <div id="abstractCN"><h3>摘要</h3><div class="keywords_container">关键词包含发明专利。</div></div>
      <h1>{TITLE}</h1></body></html>"""


def test_reader_requires_identity_and_keeps_only_public_named_sections():
    version = _version(url="https://arbitrary.example.com/claimed-citation")
    assert publisher_url(version) == f"https://doi.org/{DOI}"

    def retrieve(url):
        assert url == f"https://doi.org/{DOI}"
        return PUBLISHER, _publisher_html()

    result = inspect_publisher(version, fetcher=retrieve)
    assert result == {
        "status": "read", "version_id": "version", "source_url": PUBLISHER,
        "passages": [
            {"field": "abstract", "section": "Abstract", "text": "The policy changes city-level patent shares.",
             "url": PUBLISHER + "#abstract"},
            {"field": "publisher", "section": "Baseline results",
             "text": "Table 2 shows a positive effect on the share of invention patents.",
             "url": PUBLISHER + "#results"},
        ],
    }


@pytest.mark.parametrize("destination,html", [
    (PUBLISHER, _publisher_html(doi="10.1234/different")),
    (PUBLISHER, _publisher_html(title="A distinct paper")),
    (PUBLISHER, _publisher_html(extra_meta='<meta name="tdm-reservation" content="1">')),
    (PUBLISHER, _publisher_html(extra_meta='<meta name="robots" content="noindex, noai">')),
    ("https://journals.example.org/oauth/signin", _publisher_html()),
])
def test_reader_rejects_restricted_or_wrong_article(destination, html):
    result = inspect_publisher(_version(), fetcher=lambda _: (destination, html))
    assert result["status"] == "unavailable" and result["passages"] == []


def test_opaj_record_uses_article_identity_and_matched_abstract_metadata():
    fetcher = lambda _: (OPAJ, _opaj_html())
    record = opaj_record(OPAJ + "#citation", fetcher=fetcher)
    assert record == {
        "provider": "opaj", "source_id": DOI, "url": OPAJ, "request_url": OPAJ, "doi": DOI,
        "title": TITLE, "authors": ["杜青松", "代嘉璇"], "venue": "统计与决策", "year": 2026,
        "date": "2026", "publication_dates": {"issue": "2026"}, "kind": "published",
        "publication_type": "journal-article", "abstract": "本文使用城市层面的面板数据，报告了发明专利占比的变化。",
    }
    version = _version(provenance={"title": [{"url": OPAJ}]})
    assert publisher_url(version) == OPAJ
    assert inspect_publisher(version, fetcher=fetcher)["passages"] == [
        {"field": "abstract", "section": "摘要", "text": record["abstract"], "url": OPAJ}
    ]
    result = inspect_publisher(version, fetcher=lambda _: (OPAJ, _opaj_html(different_graph_description=True)))
    assert result["status"] == "unavailable" and result["passages"] == []
    with pytest.raises(ValueError, match="跳转"):
        opaj_record(OPAJ, fetcher=lambda _: (PUBLISHER, _opaj_html()))
