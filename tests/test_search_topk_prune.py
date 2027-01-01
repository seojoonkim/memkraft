"""Top-k upper-bound pruning must not change visible search results."""
import os
import random

import pytest

from memkraft import MemKraft
from memkraft import _search_prune as sp


def _make_store(tmp_path, n=600, seed=7):
    rnd = random.Random(seed)
    base = tmp_path / "mk"
    mk = MemKraft(base_dir=str(base))
    mk.init()
    vocab = ["deploy", "gateway", "memory", "slack", "vooy", "notion", "cron", "sync",
             "carrot", "cave", "recall", "timeout", "prefetch", "index", "budget"]
    vocab += ["w%03d" % j for j in range(300)]
    notes = base / "entities"
    notes.mkdir(parents=True, exist_ok=True)
    for i in range(n):
        words = ["2026", "hermes"] + [rnd.choice(vocab) for _ in range(rnd.randint(3, 60))]
        heading = "# " + " ".join(rnd.sample(vocab[:15], 2))
        date = "**2026-11-%02d**" % rnd.randint(1, 27)
        (notes / f"note-{i:04d}.md").write_text(heading + "\n" + date + "\n" + " ".join(words) + "\n")
    from memkraft._corpus_index import invalidate

    invalidate()
    mk = MemKraft(base_dir=str(base))
    assert len(mk.search("2026 hermes", top_k=3, cache=False)) == 3
    return mk


QUERIES = [
    "2026 hermes deploy gateway timeout",
    "hermes memory slack vooy notion sync 2026 cron",
    "carrot cave",
    "deploy gateway",
    "prefetch timeout recall index budget 2026 hermes",
    "note 0042",
]


@pytest.mark.parametrize("k", [1, 5, 12])
def test_pruned_topk_matches_full_scan(tmp_path, monkeypatch, k):
    mk = _make_store(tmp_path)
    for q in QUERIES:
        monkeypatch.delenv("MEMKRAFT_DISABLE_TOPK_PRUNE", raising=False)
        pruned = mk.search(q, top_k=k, cache=False)
        monkeypatch.setenv("MEMKRAFT_DISABLE_TOPK_PRUNE", "1")
        full = mk.search(q, top_k=k, cache=False)
        assert pruned == full, q
        if q != "note 0042":
            assert full, q


def test_prune_reads_fewer_files(tmp_path, monkeypatch):
    mk = _make_store(tmp_path)
    q = "2026 hermes prefetch timeout"
    mk.search(q, top_k=5, cache=False)  # warm index
    reads = {"n": 0}
    orig = MemKraft._safe_read

    def counting(self, path):
        reads["n"] += 1
        return orig(self, path)

    monkeypatch.setattr(MemKraft, "_safe_read", counting)
    monkeypatch.delenv("MEMKRAFT_DISABLE_TOPK_PRUNE", raising=False)
    mk.search(q, top_k=5, cache=False)
    pruned_reads = reads["n"]
    reads["n"] = 0
    monkeypatch.setenv("MEMKRAFT_DISABLE_TOPK_PRUNE", "1")
    mk.search(q, top_k=5, cache=False)
    assert pruned_reads < reads["n"]


def test_unknown_doc_tf_never_pruned(tmp_path):
    from pathlib import Path

    assert sp.score_upper_bound(
        md=Path("x.md"), query_lower="a b c", query_tokens=["ab"], interior_tokens=[],
        lin_idf={"ab": 1.0}, log_idf={"ab": 1.0}, total_lin=1.0, doc_tf=None,
    ) == 2.0
    assert not sp.can_stop(0.5, None)


LONG_QUERY = ("2026 hermes deploy gateway timeout memory slack vooy notion sync cron carrot cave recall "
              "prefetch index budget " + " ".join("w%03d" % j for j in range(0, 120, 3)))


@pytest.mark.parametrize("k", [5, 12, 80, 240])
def test_long_query_matches_full_scan(tmp_path, monkeypatch, k):
    mk = _make_store(tmp_path)
    monkeypatch.delenv("MEMKRAFT_DISABLE_TOPK_PRUNE", raising=False)
    pruned = mk.search(LONG_QUERY, top_k=k, cache=False)
    monkeypatch.setenv("MEMKRAFT_DISABLE_TOPK_PRUNE", "1")
    assert pruned == mk.search(LONG_QUERY, top_k=k, cache=False)


def test_long_query_reads_a_small_part_of_the_store(tmp_path, monkeypatch):
    """A 400-character message shares a word with nearly every note; reading them all took 10-24 s."""
    mk = _make_store(tmp_path)
    mk.search(LONG_QUERY, top_k=12, cache=False)  # warm index
    reads = []
    orig = MemKraft._safe_read
    monkeypatch.setattr(MemKraft, "_safe_read", lambda self, path: reads.append(path) or orig(self, path))
    monkeypatch.delenv("MEMKRAFT_DISABLE_TOPK_PRUNE", raising=False)
    mk.search(LONG_QUERY, top_k=12, cache=False)
    print("reads", len(reads))
    assert len(reads) < 300


def _make_dated_store(tmp_path):
    """Every note shares one word with the query; only its date sets most notes apart."""
    from datetime import date, timedelta

    base = tmp_path / "mk"
    MemKraft(base_dir=str(base)).init()
    notes = base / "entities"
    notes.mkdir(parents=True, exist_ok=True)
    today = date.today()
    ages = [0, 6, 7, 29, 30, 45, 200, 400, -1, -40, -400]  # negative: a date in the future
    for i in range(900):
        age = ages[i % len(ages)] if i < 330 else 200 + i
        stamp = (today - timedelta(days=age)).isoformat()
        (notes / f"note-{i:04d}.md").write_text(f"# Note\n**{stamp}**\nhermes filler{i} topic{i % 9}\n")
    from memkraft._corpus_index import invalidate

    invalidate()
    return MemKraft(base_dir=str(base))


DATED_QUERY = "hermes " + " ".join("filler%d" % i for i in range(0, 60, 2))


@pytest.mark.parametrize("k", [12, 80, 150, 240])
def test_dated_notes_match_full_scan(tmp_path, monkeypatch, k):
    mk = _make_dated_store(tmp_path)
    monkeypatch.delenv("MEMKRAFT_DISABLE_TOPK_PRUNE", raising=False)
    pruned = mk.search(DATED_QUERY, top_k=k, cache=False)
    monkeypatch.setenv("MEMKRAFT_DISABLE_TOPK_PRUNE", "1")
    assert pruned == mk.search(DATED_QUERY, top_k=k, cache=False)


def test_old_notes_sharing_only_a_common_word_are_not_read(tmp_path, monkeypatch):
    """The widest recall window used to read every note: each could still get the recency bonus."""
    mk = _make_dated_store(tmp_path)
    mk.search(DATED_QUERY, top_k=150, cache=False)  # warm index
    reads = []
    orig = MemKraft._safe_read
    monkeypatch.setattr(MemKraft, "_safe_read", lambda self, path: reads.append(path) or orig(self, path))
    monkeypatch.delenv("MEMKRAFT_DISABLE_TOPK_PRUNE", raising=False)
    mk.search(DATED_QUERY, top_k=150, cache=False)
    print("reads", len(reads))
    assert len(reads) < 450


def _make_inflected_store(tmp_path):
    """Old notes quoting the query with word endings attached, among fresher ones sharing a word."""
    from datetime import date

    base = tmp_path / "mk"
    MemKraft(base_dir=str(base)).init()
    notes = base / "entities"
    notes.mkdir(parents=True, exist_ok=True)
    today = date.today().isoformat()
    for i in range(900):
        if i < 60:
            body = "시간 초과 filler%d" % i
        elif i < 400:
            body = "**%s**\n회상 filler%d" % (today, i)
        elif i < 410:
            # "회상 시간" and "시간 초과" are both quoted, but only inside longer words.
            body = "회상 재회상 시간이 매시간 초과된다고 " + " ".join("pad%d" % j for j in range(300))
        else:
            body = "other filler%d" % i
        (notes / f"note-{i:04d}.md").write_text("# Note\n" + body + "\n", encoding="utf-8")
    from memkraft._corpus_index import invalidate

    invalidate()
    return MemKraft(base_dir=str(base))


@pytest.mark.parametrize("k", [12, 70, 80, 150])
def test_phrase_inside_longer_words_matches_full_scan(tmp_path, monkeypatch, k):
    mk = _make_inflected_store(tmp_path)
    monkeypatch.delenv("MEMKRAFT_DISABLE_TOPK_PRUNE", raising=False)
    pruned = mk.search("회상 시간 초과", top_k=k, cache=False)
    monkeypatch.setenv("MEMKRAFT_DISABLE_TOPK_PRUNE", "1")
    full = mk.search("회상 시간 초과", top_k=k, cache=False)
    if k > 60:
        assert any(hit["match"].startswith("note-040") for hit in full)
    assert pruned == full


@pytest.mark.parametrize("seed", range(6))
def test_random_queries_match_full_scan(tmp_path, monkeypatch, seed):
    """Random notes with word endings, dates and repeats; every window must equal a full scan."""
    from datetime import date, timedelta

    from memkraft._corpus_index import invalidate

    rnd = random.Random(seed)
    words = ["회상", "시간", "초과", "기록", "색인", "sync", "cron", "deploy", "note", "gate", "way", "gateway"]
    endings = ["", "", "", "이", "을", "된다고", "s", "ed"]
    base = tmp_path / "mk"
    MemKraft(base_dir=str(base)).init()
    notes = base / "entities"
    notes.mkdir(parents=True, exist_ok=True)
    for i in range(700):
        body = [rnd.choice(["", "", "재", "매", "re"]) + rnd.choice(words[:rnd.randint(1, 12)]) + rnd.choice(endings)
                for _ in range(rnd.choice([2, 5, 20, 120]))]
        stamp = (date.today() - timedelta(days=rnd.choice([0, 3, 8, 40, 300]))).isoformat()
        head = "**%s**\n" % stamp if rnd.random() < 0.5 else ""
        (notes / f"n{i:04d}.md").write_text("# Note\n%s%s\n" % (head, " ".join(body)), encoding="utf-8")
    invalidate()
    mk = MemKraft(base_dir=str(base))
    for _ in range(12):
        query = " ".join(rnd.choice(words) for _ in range(rnd.randint(2, 9)))
        for k in (5, 12, 80, 240):
            monkeypatch.delenv("MEMKRAFT_DISABLE_TOPK_PRUNE", raising=False)
            pruned = mk.search(query, top_k=k, cache=False)
            monkeypatch.setenv("MEMKRAFT_DISABLE_TOPK_PRUNE", "1")
            assert pruned == mk.search(query, top_k=k, cache=False), (query, k)
