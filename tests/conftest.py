import pytest

from harvester import bibliographic, cnki, sources


@pytest.fixture
def offline_bibliographic_sources(monkeypatch):
    def unavailable(*args, **kwargs):
        raise sources.SourceError("No live bibliography in this workbench test")

    monkeypatch.setattr(bibliographic, "lookup_doi", unavailable)
    monkeypatch.setattr(bibliographic, "lookup_datacite_doi", unavailable)
    monkeypatch.setattr(cnki, "locate_article", unavailable)
