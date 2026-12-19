"""search() ranks bitemporal fact files and quotes only still-true values."""
from memkraft import MemKraft


def _store(tmp_path):
    mk = MemKraft(base_dir=str(tmp_path))
    mk.fact_add("Project Atlas", "lead", "Sam leads the Atlas project", valid_from="2026-01-01")
    mk.fact_add("Project Atlas", "lead", "Ana leads the Atlas project", valid_from="2026-02-01")
    return mk


def test_fact_files_are_searchable(tmp_path):
    files = [r["file"] for r in _store(tmp_path).search("Ana Atlas lead", top_k=5)]
    assert "facts/project-atlas.md" in files


def test_retired_fact_value_never_quoted(tmp_path):
    hits = _store(tmp_path).search("Atlas project lead", top_k=5)
    fact_hits = [r for r in hits if r["file"] == "facts/project-atlas.md"]
    assert fact_hits, hits
    for r in fact_hits:
        assert "Sam" not in r.get("snippet", "")
        assert "Ana" in r.get("snippet", "")


def test_retired_only_match_is_not_returned(tmp_path):
    hits = _store(tmp_path).search("Sam", top_k=5)
    assert all(r["file"] != "facts/project-atlas.md" for r in hits)
