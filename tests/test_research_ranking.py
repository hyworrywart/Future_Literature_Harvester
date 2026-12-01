from harvester.research_ranking import ranked_deliverable


def test_ranked_item_bibliography_belongs_to_in_scope_version():
    plan = {
        "start_date": "2025-06-01", "end_date": "2026-11-30",
        "deliverable": {"kind": "ranked_papers", "target_count": 1, "ranking_metric": "openalex_citations"},
    }
    published = {
        "id": "ver_publication", "kind": "published", "title": "Journal title",
        "date": "2026-12-01", "publication_type": "journal-article", "screening_status": "included",
    }
    preprint = {
        "id": "ver_preprint", "kind": "preprint", "title": "Preprint title", "venue": "arXiv",
        "authors": ["Ada Scholar"], "date": "2026-10-01", "publication_type": "preprint",
        "screening_status": "included", "openalex_citation": {
            "source": "openalex", "openalex_id": "W42", "count": 0, "observed_at": "2026-11-30T21:00:00+00:00",
        },
    }
    work = {"id": "work_paper", "title": published["title"], "versions": [published, preprint]}

    result = ranked_deliverable(plan, [work])

    item, = result["items"]
    assert (item["version_id"], item["title"], item["authors"], item["venue"]) == (
        preprint["id"], preprint["title"], preprint["authors"], preprint["venue"],
    )
    assert item["publication_date"] == preprint["date"]
    assert item["citation_count"] == 0
