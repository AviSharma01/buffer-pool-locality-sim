"""verify/findings.py fails when the numbers contradict a claim in FINDINGS.md.

Each case starts from numbers that satisfy every claim and breaks one.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "verify"))
import findings  # noqa: E402
from findings import Measured, Point  # noqa: E402


def run(lru: int, innodb: int, pg: int, opt: int, changed: dict | None = None) -> Measured:
    """Reads at every pool, or per pool where `changed` gives a dict. Changed
    policies default to what the claims say: promote=any reads as InnoDB-style,
    old=95 and ring=off as LRU; the newer policies read as InnoDB-style too."""
    pools = {"1/8": 100, "1/4": 200, "1/2": 400}
    reads = {"lru": lru, "innodb": innodb, "pg": pg, "opt": opt}
    reads |= {p: innodb for p in ("sieve", "s3fifo", "s3fifo:move=1", "arc")}
    reads |= {"fifo": lru + 50, "clock": lru + 20}
    reads |= {"innodb:promote=any": innodb, "pg:ring=off": lru}
    reads |= {f"innodb:old={p}": lru if p == 95 else innodb for p in findings.OLD_SHARES}
    reads |= changed or {}
    points = {
        (pool, p): Point(r[pool] if isinstance(r, dict) else r, 300)
        for pool in pools
        for p, r in reads.items()
    }
    return Measured(800, pools, points)


SCAN = {"sieve": 650, "arc": 960}  # SIEVE best with full scans, ARC barely better than LRU
JOINS = SCAN | {
    "arc": {"1/8": 960, "1/4": 600, "1/2": 960},  # ARC best at 1/4 on analytics
    "innodb:promote=any": 730,
    "s3fifo": 950,
    "s3fifo:move=1": 820,
}
GOOD = {
    "reports": lambda: run(1000, 760, 780, 470, SCAN),
    "analytics": lambda: run(1000, 700, 720, 400, JOINS),
    "oltp": lambda: run(1000, 920, 990, 600),
    "ranges": lambda: run(1000, 910, 980, 600),
    "warehouse": lambda: run(1000, 960, 985, 700),
}
REREAD = {"oltp": 45, "reports": 45, "ranges": 0, "warehouse": 351, "analytics": 4210}


def good() -> tuple[dict, dict]:
    m = {(t, v): GOOD[t]() for t, v in findings.variants()}
    uses = {
        (t, v): {
            "lru": {"1": 10, "2–9": 500, "10–99": 300, "100+": 5},
            "innodb": {"1": 10, "2–9": 510, "10–99": 150, "100+": 5},
        }
        for t, v in findings.variants()
        if t in findings.NO_SCANS
    }
    return m, uses


def claims(m: dict, uses: dict, gap: dict | None = None) -> tuple[dict, list[str]]:
    return findings.claims(m, uses, REREAD, gap or {"innodb": 0, "pg": 0})


def test_good_numbers_pass() -> None:
    m, uses = good()
    texts, failed = claims(m, uses)
    assert failed == []
    assert "22–30% fewer pages" in texts["summary"]
    assert "within 0% of LRU), and InnoDB-style's" in texts["summary"]
    assert "22–30% fewer pages from disk than LRU" in texts["headline"]
    assert "re-reads at most 45 pages on the first three and 351 on `warehouse`" in texts["limit"]
    assert "4,210 pages" in texts["limit"]
    assert "it reads 35% fewer pages than LRU on `reports`" in texts["summary"]
    assert "ARC reads only 4% fewer there" in texts["summary"]
    assert (
        "it leads the default policies on `analytics` (40% fewer than LRU, SIEVE 35%)"
        in texts["summary"]
    )
    assert "5% fewer with two (the default) and 18% with one" in texts["summary"]
    assert "and SIEVE 35%; LRU needs" in texts["headline"]
    assert json.loads(texts["site"]) == {
        "scan_saving": "22–30%",
        "scan_memory": "0.8×",
        "sieve_saving": "35%",
    }, "the front page shows the headline's own numbers"


def put(trace: str, label: str, *args, **changed):
    return lambda m, u: m.__setitem__((trace, label), run(*args, changed or None))


@pytest.mark.parametrize(
    ("change", "claim"),
    [
        (put("analytics", "seed 11", 1000, 900, 720, 400), "15%+"),
        (put("warehouse", "seed 23", 1000, 960, 950, 700), "within 4%"),
        (put("ranges", "seed 23", 1000, 990, 980, 600), "2.5%+ less"),
        # saves plenty, but on pages few queries use
        (
            lambda m, u: u["oltp", "skew 1.3"]["innodb"].update({"2–9": 300, "10–99": 290}),
            "pages 10+ queries use carry 40%+",
        ),
        (
            lambda m, u: u["warehouse", "seed 7"]["innodb"].update({"2–9": 700}),
            "saves reads at 1/4",
        ),
        # the ring is not what helps
        (
            lambda m, u: m.__setitem__(
                ("analytics", "seed 23"),
                run(1000, 700, 720, 400, {"pg:ring=off": 850, "innodb:promote=any": 730}),
            ),
            "without its ring",
        ),
        # the later-query rule changes a read where it shouldn't, or doesn't help
        (
            lambda m, u: m.__setitem__(
                ("ranges", "skew 0.9"), run(1000, 910, 980, 600, {"innodb:promote=any": 911})
            ),
            "reads exactly the same",
        ),
        (
            lambda m, u: m.__setitem__(
                ("warehouse", "seed 11"), run(1000, 960, 985, 700, {"innodb:promote=any": 963})
            ),
            "under 0.2%",
        ),
        (put("analytics", "seed 7", 1000, 700, 720, 400), "the later-query rule saves reads"),
        # entering at the head still saves
        (
            lambda m, u: m.__setitem__(
                ("oltp", "seed 11"), run(1000, 920, 990, 600, {"innodb:old=95": 970})
            ),
            "saves at most 2%",
        ),
        (put("warehouse", "seed 7", 1000, 960, 985, 900), "15%+"),
        (
            put("warehouse", "seed 11", 1000, 1000, 1000, 700),
            "on warehouse, InnoDB-style reads less",
        ),
        # a policy gets a third of Optimal's saving without full scans
        (put("oltp", "seed 23", 1000, 920, 990, 800), "a third of Optimal's saving"),
        # SIEVE isn't the best, ARC saves plenty, S3-FIFO's threshold doesn't matter
        (
            put("reports", "skew 0.9", 1000, 760, 780, 470, sieve=800, arc=960),
            "SIEVE reads the least",
        ),
        (
            put("reports", "seed 23", 1000, 760, 780, 470, sieve=650, arc=850),
            "ARC reads at most 10%",
        ),
        (
            lambda m, u: m.__setitem__(
                ("analytics", "seed 23"),
                run(
                    1000,
                    700,
                    720,
                    400,
                    SCAN | {"innodb:promote=any": 730, "s3fifo": 950, "s3fifo:move=1": 940},
                ),
            ),
            "saves 5+ points more with move=1",
        ),
        (
            lambda m, u: m.__setitem__(
                ("analytics", "seed 11"), run(1000, 700, 720, 400, JOINS | {"sieve": 580})
            ),
            "ARC reads the least of the default policies",
        ),
        # a newer policy far from InnoDB-style without full scans
        (put("ranges", "seed 11", 1000, 910, 980, 600, sieve=860), "within 3 points"),
    ],
)
def test_numbers_that_contradict_a_claim_fail_it(change, claim: str) -> None:
    m, uses = good()
    change(m, uses)
    _, failed = claims(m, uses)
    assert any(claim in f for f in failed), failed


def test_a_small_share_on_warehouse_is_not_a_claim() -> None:
    m, uses = good()
    uses["warehouse", "seed 7"]["innodb"].update({"2–9": 400, "10–99": 290})
    texts, failed = claims(m, uses)
    assert failed == []
    assert "`warehouse`, whose saving" not in texts["summary"]


def test_the_model_must_agree_on_analytics() -> None:
    m, uses = good()
    _, failed = claims(m, uses, {"innodb": 0, "pg": 3})
    assert failed == ["the independent model reads what the engine does on analytics (pg)"]


def test_the_document_must_have_every_block_and_no_others() -> None:
    doc = "<!-- findings:summary -->\nold\n<!-- /findings:summary -->\n"
    assert findings.fill(doc, {"summary": "new"}, "README.md") == (
        "<!-- findings:summary -->\nnew\n<!-- /findings:summary -->\n"
    )
    with pytest.raises(SystemExit, match="README.md has no block for"):
        findings.fill(doc, {"summary": "new", "results": "x"}, "README.md")
    with pytest.raises(SystemExit, match="README.md has a block findings.py doesn't write"):
        findings.fill(doc, {"headline": "new"}, "README.md")


def test_a_reused_variant_must_be_the_one_it_should_be(tmp_path: Path, monkeypatch) -> None:
    import gzip
    import json

    path = tmp_path / "oltp-seed-11.trace.json.gz"
    monkeypatch.setattr(findings, "trace_path", lambda trace, label: path)
    path.write_bytes(gzip.compress(json.dumps({"variant": {"seed": 23}}).encode()))
    with pytest.raises(SystemExit, match="records {'seed': 23}; run with --recapture"):
        findings.capture("oltp", "seed 11")
    path.write_bytes(gzip.compress(json.dumps({"variant": {"seed": 11}}).encode()))
    assert findings.capture("oltp", "seed 11") == path
    skew = {"params": ["user=zipf(0.9, 1..100000)"]}
    path.write_bytes(gzip.compress(json.dumps({"variant": skew}).encode()))
    assert findings.capture("oltp", "skew 0.9") == path
    path.write_bytes(gzip.compress(json.dumps({}).encode()))
    assert findings.capture("analytics", "seed 7") == path, "uncommitted: captured, no variant"


def test_only_committed_traces_are_read_from_traces() -> None:
    assert findings.trace_path("oltp", "seed 7") == findings.REPO / "traces/oltp.trace.json.gz"
    assert findings.trace_path("analytics", "seed 7").parent == findings.VARIANT_DIR
    assert ("warehouse", "skew 0.9") not in findings.variants()
    assert len(findings.variants()) == 3 * 5 + 2 * 3


def test_the_saving_share_says_all_rather_than_over_100_percent() -> None:
    text = findings.warm_text({("oltp", "seed 7"): 1.15, ("ranges", "skew 1.3"): 0.46})
    assert text == (
        "pages used by 10 or more queries account for 46% to all of the saving "
        "(the least on `ranges` at skew 1.3)."
    )
    text = findings.warm_text({("oltp", "seed 7"): 0.9, ("ranges", "seed 7"): 0.75})
    assert "75% to 90% of the saving (the least on `ranges` at seed 7)" in text


def grid_run(innodb: float, arc: float = 0.98) -> Measured:
    """LRU reads 1,000 pages in every pool; InnoDB-style reads `innodb` of that."""
    pools = {"1/8": 100, "1/4": 200, "1/2": 400}
    reads = {"lru": 1000, "innodb": round(1000 * innodb), "arc": round(1000 * arc)}
    reads |= {"pg": 900, "sieve": 800, "s3fifo": 850}
    return Measured(
        800, pools, {(pool, p): Point(r, None) for pool in pools for p, r in reads.items()}
    )


def grid_runs(rare: float = 0.9) -> dict:
    """Reports every 1,000 queries save 40% (a seed at 38%), every 10,000 `1 - rare`."""
    share = {1000: 0.6, 3000: 0.75, 10000: rare}
    return {
        (e, k, s): grid_run(share[e] + (0.02 if (e, s) == (1000, 11) else 0), arc=1.01)
        for e in findings.GRID_EVERY
        for k in findings.GRID_SKEW
        for s in findings.GRID_SEEDS
    }


def test_the_grid_gives_each_cell_its_middle_and_range_over_the_seeds() -> None:
    text, failed = findings.grid_data(grid_runs())
    data = json.loads(text)
    assert failed == []
    assert data["cells"]["innodb"]["1/2"][0] == [[40, 38, 40]] * 3
    assert data["cells"]["innodb"]["1/2"][-1] == [[10, 10, 10]] * 3
    assert data["cells"]["arc"]["1/8"][1] == [[-1, -1, -1]] * 3
    assert data["sentence"] == (
        "With half the database in memory, InnoDB-style reads 40% fewer pages than LRU "
        "with a sales report every 1,000 queries, and 10% with one every 10,000."
    )
    assert data["home"] == {"every": 3000, "skew": "1.1"}
    assert list(data["policies"]) == list(findings.GRID_POLICIES)


def test_the_grid_fails_if_frequent_reports_stop_saving_more() -> None:
    _, failed = findings.grid_data(grid_runs(rare=0.6))
    assert failed == ["on the grid, InnoDB-style at 1/2 saves more with frequent reports than rare"]


def test_the_grid_sentence_reads_a_range_and_a_loss() -> None:
    cells = [
        [[34, 34, 35], [39, 38, 39], [44, 44, 44]],
        [[0, 0, 0]] * 3,
        [[-1, -2, 0], [2, 2, 2], [5, 4, 5]],
    ]
    assert findings.grid_sentence("arc", "1/8", cells) == (
        "With an eighth of the database in memory, ARC reads 34–44% fewer pages than LRU "
        "with a sales report every 1,000 queries, and -1% to 5% with one every 10,000."
    )


def test_the_grid_uses_the_scenario_itself_for_its_home_cell() -> None:
    assert findings.grid_changes(3000, "1.1", 7) == (None, None, None)
    assert findings.grid_changes(1000, "0.9", 11) == (
        11,
        "user=zipf(0.9, 1..100000)",
        "Sales report=1000",
    )
    home = findings.grid_capture(3000, "1.1", 7, again=False)
    assert home == findings.REPO / "traces" / "reports.trace.json.gz"


def test_a_reused_grid_variant_must_record_its_every(tmp_path: Path, monkeypatch) -> None:
    import gzip

    monkeypatch.setattr(findings, "VARIANT_DIR", tmp_path)
    path = tmp_path / "grid" / "reports-every-1000-skew-1.1-seed-7.trace.json.gz"
    path.parent.mkdir()
    path.write_bytes(gzip.compress(json.dumps({"variant": {}}).encode()))
    with pytest.raises(SystemExit, match="records {}; run with --recapture"):
        findings.grid_capture(1000, "1.1", 7, again=False)
    path.write_bytes(
        gzip.compress(json.dumps({"variant": {"every": ["Sales report=1000"]}}).encode())
    )
    assert findings.grid_capture(1000, "1.1", 7, again=False) == path
