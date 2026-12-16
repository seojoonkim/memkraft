"""Regression tests for MemKraft.dedup() lossless upper-bound pruning (#33).

Verifies that _find_duplicate_fact_pairs() and MemKraft.dedup() match the exact
SequenceMatcher(None, fact1, fact2).ratio() >= 0.85 contract while pruning
impossible pairs before running full sequence matching.
"""
from __future__ import annotations

import random
import tempfile
import time
import unittest
from difflib import SequenceMatcher
from pathlib import Path
from unittest import mock

import memkraft.core as core_mod
from memkraft.core import MemKraft, _find_duplicate_fact_pairs


def _reference_dedup_pairs(all_facts, threshold: float = 0.85):
    """Naive O(N^2) reference matching the original MemKraft.dedup() loop."""
    duplicates = []
    seen = set()
    for i, (_entity1, fact1, path1) in enumerate(all_facts):
        for j, (_entity2, fact2, path2) in enumerate(all_facts):
            if i >= j:
                continue
            pair_key = (min(path1, path2), max(path1, path2), min(fact1, fact2))
            if pair_key in seen:
                continue
            similarity = SequenceMatcher(None, fact1, fact2).ratio()
            if similarity >= threshold:
                duplicates.append({
                    "fact1": fact1[:60],
                    "path1": path1,
                    "fact2": fact2[:60],
                    "path2": path2,
                    "similarity": round(similarity, 2),
                })
                seen.add(pair_key)
    return duplicates


class TestDedupPerformanceAndParity(unittest.TestCase):
    def test_empty_and_single_fact(self):
        self.assertEqual(_find_duplicate_fact_pairs([]), [])
        self.assertEqual(
            _find_duplicate_fact_pairs([("a", "- single fact entry", "entities/a.md")]),
            [],
        )

    def test_exact_parity_with_reference_across_edge_cases(self):
        # Includes:
        # - exact duplicates within the same file (3x) and across files
        # - near-duplicates right above and right below 0.85
        # - length 80 vs length 100 prefix match (ratio = 160/180 = 0.8889 >= 0.85,
        #   even though abs(100 - 80) / 100 = 0.20 > 0.15)
        # - Unicode / Korean strings
        base_80 = "- " + ("abcdefghij" * 7) + "abcdefgh"
        base_100 = base_80 + ("0123456789" * 2)
        self.assertEqual(len(base_80), 80)
        self.assertEqual(len(base_100), 100)

        all_facts = [
            ("a", "- Simon Kim leads Hashed venture studio in Seoul", "entities/a.md"),
            ("b", "- Simon Kim leads Hashed venture studio in Seoul!", "entities/b.md"),
            ("a", "- **Source:** Manual boilerplate entry", "entities/a.md"),
            ("a", "- **Source:** Manual boilerplate entry", "entities/a.md"),
            ("a", "- **Source:** Manual boilerplate entry", "entities/a.md"),
            ("c", "- **Source:** Manual boilerplate entry", "entities/c.md"),
            ("d", base_80, "entities/d.md"),
            ("e", base_100, "entities/e.md"),
            ("f", "- Completely unrelated short note", "entities/f.md"),
            ("g", "- 서울 오피스에서 주간 아키텍처 리뷰를 진행함", "entities/g.md"),
            ("h", "- 서울 오피스에서 주간 아키텍처 리뷰를 진행함.", "entities/h.md"),
            ("i", "- Deploy pipeline uses blue-green rollout strategy", "entities/i.md"),
            ("j", "- Deploy pipeline uses canary rollout strategy today", "entities/j.md"),
            ("k", "- alpha beta gamma delta epsilon", "entities/k.md"),
            ("l", "- alpha beta gamma delta epsilo!", "entities/l.md"),
            ("m", "- alpha beta gamma delta xxxxxxx", "entities/m.md"),
        ]

        expected = _reference_dedup_pairs(all_facts)
        actual = _find_duplicate_fact_pairs(all_facts)
        self.assertEqual(actual, expected)

        # Explicitly verify the 80-vs-100 char match is not dropped by length pruning.
        matched_paths = {(d["path1"], d["path2"]) for d in actual}
        self.assertIn(("entities/d.md", "entities/e.md"), matched_paths)
        self.assertIn(("entities/g.md", "entities/h.md"), matched_paths)

    def test_exact_parity_when_falling_back_from_bitset(self):
        all_facts = [
            ("a", "- Postgres primary replica lag exceeded 500ms", "entities/a.md"),
            ("b", "- Postgres primary replica lag exceeded 500ms!", "entities/b.md"),
            ("c", "- Unrelated frontend CSS grid layout note", "entities/c.md"),
            ("d", "- Redis cluster eviction policy set to allkeys-lru", "entities/d.md"),
            ("e", "- Redis cluster eviction policy set to allkeys-lfu", "entities/e.md"),
        ]
        expected = _reference_dedup_pairs(all_facts)
        with mock.patch.object(core_mod, "_DEDUP_MAX_BITSET_BITS", 1):
            actual = _find_duplicate_fact_pairs(all_facts)
        self.assertEqual(actual, expected)

    def test_prunes_unrelated_pairs_without_calling_full_ratio(self):
        all_facts = [
            ("e0", "- aaaaaaaaaaaa 111111111111", "entities/e0.md"),
            ("e1", "- bbbbbbbbbbbb 222222222222", "entities/e1.md"),
            ("e2", "- cccccccccccc 333333333333", "entities/e2.md"),
            ("e3", "- dddddddddddd 444444444444", "entities/e3.md"),
            ("e4", "- short fact x", "entities/e4.md"),
            ("e5", "- " + ("z" * 120), "entities/e5.md"),
        ]

        ratio_calls = 0
        real_matcher = SequenceMatcher

        class CountingMatcher(real_matcher):
            def ratio(self):
                nonlocal ratio_calls
                ratio_calls += 1
                return super().ratio()

        with mock.patch.object(core_mod, "SequenceMatcher", CountingMatcher):
            result = _find_duplicate_fact_pairs(all_facts)

        self.assertEqual(result, [])
        self.assertEqual(ratio_calls, 0)

    def test_dedup_end_to_end_on_3660_bullet_store(self):
        rng = random.Random(2026)
        alphabet = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
        verbs = [
            "adopted", "archived", "audited", "benchmarked", "cached", "checked",
            "compiled", "configured", "deployed", "deprecated", "documented",
            "enabled", "exported", "indexed", "inspected", "migrated", "monitored",
            "patched", "pinned", "profiled", "pruned", "published", "rebuilt",
            "recorded", "reduced", "refactored", "replayed", "resolved", "restored",
            "rotated", "scaled", "scheduled", "sharded", "shipped", "synced",
            "tested", "trimmed", "tuned", "updated", "validated", "verified",
        ]

        with tempfile.TemporaryDirectory(prefix="mk-dedup-scale-") as tmpdir:
            mk = MemKraft(base_dir=tmpdir)
            mk.init()

            # Build 332 entity files totaling >= 3,660 bullet facts plus known duplicates.
            injected_near_a = "- Incident 9918 resolved by switching checkpoint sync to fsync mode"
            injected_near_b = "- Incident 9918 resolved by switching checkpoint sync to fsync mode!"
            injected_exact = "- Quarterly capacity audit completed for primary Europe cluster"

            total_bullets = 0
            for file_idx in range(332):
                lines = [f"# Entity {file_idx}", "", "## Key Points"]
                bullets_in_file = 11 if file_idx < 330 else 15
                for b_idx in range(bullets_in_file):
                    verb = verbs[(file_idx * 17 + b_idx * 7) % len(verbs)]
                    token_count = rng.randint(3, 10)
                    tokens = [
                        "".join(rng.choices(alphabet, k=rng.randint(5, 11)))
                        for _ in range(token_count)
                    ]
                    lines.append(
                        f"- [{file_idx:03d}.{b_idx:02d}] {verb} {' '.join(tokens)} [Source: batch-{file_idx}]"
                    )
                    total_bullets += 1
                if file_idx == 10:
                    lines.append(f"{injected_near_a} [Source: run-1]")
                    lines.append(f"{injected_exact} [Source: run-1]")
                elif file_idx == 250:
                    lines.append(f"{injected_near_b} [Source: run-2]")
                    lines.append(f"{injected_exact} [Source: run-2]")
                (mk.entities_dir / f"entity-{file_idx:03d}.md").write_text(
                    "\n".join(lines) + "\n", encoding="utf-8"
                )

            self.assertGreaterEqual(total_bullets, 3660)

            t0 = time.perf_counter()
            results = mk.dedup(dry_run=True)
            elapsed = time.perf_counter() - t0

            # Original O(N^2) SequenceMatcher did not finish in 300s at this size.
            self.assertLess(elapsed, 15.0, f"dedup took too long: {elapsed:.2f}s")

            matched_pairs = {
                (frozenset((d["path1"], d["path2"])), frozenset((d["fact1"], d["fact2"])))
                for d in results
            }
            self.assertIn(
                (
                    frozenset(("entities/entity-010.md", "entities/entity-250.md")),
                    frozenset((injected_near_a[:60], injected_near_b[:60])),
                ),
                matched_pairs,
            )
            self.assertIn(
                (
                    frozenset(("entities/entity-010.md", "entities/entity-250.md")),
                    frozenset((injected_exact[:60],)),
                ),
                matched_pairs,
            )

    def test_randomized_parity_with_reference(self):
        rng = random.Random(1337)
        pool = [
            "alpha", "beta", "gamma", "delta", "cache", "index", "query",
            "store", "event", "graph", "ledger", "Seoul", "Berlin", "v4.5",
        ]
        all_facts = []
        for idx in range(90):
            base = "- " + " ".join(rng.choices(pool, k=rng.randint(3, 9)))
            path = f"entities/f{idx % 12}.md"
            all_facts.append((f"f{idx % 12}", base, path))
            if idx % 9 == 0:
                # Near duplicate (small edit)
                mutated = base[:-1] + "?" if len(base) > 12 else base + "!"
                all_facts.append((f"f{(idx + 1) % 12}", mutated, f"entities/f{(idx + 1) % 12}.md"))
            elif idx % 13 == 0:
                # Exact duplicate in same or different file
                all_facts.append((f"f{idx % 12}", base, path))

        self.assertEqual(
            _find_duplicate_fact_pairs(all_facts),
            _reference_dedup_pairs(all_facts),
        )


if __name__ == "__main__":
    unittest.main()
