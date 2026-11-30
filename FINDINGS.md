# Findings

What changes when the same SQLite workloads run through different buffer-pool
policies. Numbers are pages read from disk, compared with LRU at the same
memory. `python verify/findings.py --check` recomputes every number here and
fails if a claim stops holding.

<!-- findings:summary -->
1. **Full scans are where the policies differ most.** On `reports` (an online shop's queries plus periodic full-table reports) and `analytics` (decision-support queries) with half the database in memory, InnoDB-style and PostgreSQL-style read 16–35% fewer pages than LRU, and LRU needs 1.4–1.6× the memory to match. PostgreSQL-style's edge there is its scan ring (without it, it reads within 4% of LRU), and InnoDB-style's is where new pages enter (finding 2). Without full scans (`oltp` is the shop's queries without the reports, `ranges` has only short ones, `warehouse` is order processing), PostgreSQL-style is within 3% of LRU.
2. **InnoDB-style helps without full scans too:** 6–9% fewer reads than LRU with a quarter of the database in memory on `oltp` and `ranges`, and 1% on `warehouse`. The cause is where a new page enters: partway down the list, at the head of its old sublist, so a page that isn't used again leaves from there instead of pushing out pages that are. With new pages entering at the head (old sublist 95%), it saves at most 2% on any trace. On `oltp` and `ranges`, pages used by 10 or more queries account for 46% to all of the saving (the least on `ranges` at skew 1.3).
3. Optimal reads 18–45% less than LRU with a quarter of the database in memory. The best of the others at their default settings gets 7–28% of that saving without full scans and 32–56% with them.
4. **Of three newer policies, SIEVE leads with full scans and half the database in memory.** There it reads 25–40% fewer pages than LRU on `reports` and `analytics`, the least of the default policies on every variant, and LRU needs 1.5–1.6× the memory to match. ARC reads only 0–6% fewer there, yet with a quarter of the database in memory it leads the default policies on `analytics` (17–19% fewer than LRU, SIEVE 14–16%). S3-FIFO depends on how many hits move a page out of its small queue: on `analytics` with a quarter of the database in memory it reads 5% fewer with two (the default) and 16–18% with one. Without full scans, all three save about as much as InnoDB-style (within 3 percentage points, with a quarter of the database in memory).
<!-- /findings:summary -->

## The numbers

Pages read from disk, % fewer than LRU, lowest to highest across each
workload's variants. "LRU needs" is the memory LRU needs to match the better of
InnoDB-style and PostgreSQL-style.

<!-- findings:results -->
| Trace | Pool | InnoDB-style | PostgreSQL-style | SIEVE | S3-FIFO | ARC | Optimal | LRU needs |
|---|---|---|---|---|---|---|---|---|
| oltp | 1/8 | 7–10% | 1–2% | 7–12% | 9–13% | 8–13% | 39–40% | 1.3× |
| oltp | 1/4 | 6–8% | 1–2% | 7–9% | 6–9% | 5–7% | 35–45% | 1.1–1.2× |
| oltp | 1/2 | 1–4% | 1–2% | 2–6% | -1% to 5% | 1–3% | 12–46% | 1.0× |
| reports | 1/8 | 6–9% | 5–8% | 8–12% | 8–11% | 7–10% | 24–28% | 1.6–2.7× |
| reports | 1/4 | 9–15% | 9–13% | 12–17% | 9–19% | 7–15% | 33–39% | 1.5–2.7× |
| reports | 1/2 | 16–30% | 16–27% | 25–31% | 13–23% | 1–6% | 53–56% | 1.4–1.6× |
| ranges | 1/8 | 10–11% | 1–3% | 11–15% | 13–15% | 11–13% | 38–41% | 1.3–1.4× |
| ranges | 1/4 | 7–9% | 2–3% | 8–11% | 8–10% | 7–9% | 36–41% | 1.1–1.2× |
| ranges | 1/2 | 1–4% | 1–2% | 1–4% | -1% to 2% | 1–4% | 6–33% | 1.0× |
| warehouse | 1/8 | 5–7% | 2–3% | 0–2% | 6–7% | 6–7% | 44% | 1.1× |
| warehouse | 1/4 | 1% | -1% | 0% | -1% to 0% | 1–2% | 18–20% | 1.0× |
| warehouse | 1/2 | 0% | 0% | 0% | 0% | 0% | 0% | 0.8× |
| analytics | 1/8 | 1–4% | 5–6% | 2–4% | 5% | 5% | 17% | 4.5–4.6× |
| analytics | 1/4 | 12–15% | 11–12% | 14–16% | 5% | 17–19% | 33–34% | 2.7–2.9× |
| analytics | 1/2 | 27–35% | 27–28% | 39–40% | 19–20% | 0% | 63% | 1.5× |
<!-- /findings:results -->

## What the savings come from

Each policy with one rule changed (`--policy innodb:old=20` and so on), % fewer
pages read than LRU, lowest to highest across each workload's variants.

<!-- findings:causes -->
| Policy | oltp (1/4) | ranges (1/4) | warehouse (1/4) | reports (1/2) | analytics (1/2) |
|---|---|---|---|---|---|
| InnoDB-style, old sublist 5% | 2–4% | 3–6% | -5% to -2% | 28–44% | 36–51% |
| InnoDB-style, old sublist 20% | 6–8% | 8–10% | 0–1% | 26–39% | 35–45% |
| InnoDB-style (old sublist 3/8) | 6–8% | 7–9% | 1% | 16–30% | 27–35% |
| InnoDB-style, old sublist 50% | 5–6% | 4–7% | 1% | 11–26% | 22–27% |
| InnoDB-style, old sublist 75% | 2–3% | 2–3% | 0% | 3–13% | 10–13% |
| InnoDB-style, old sublist 95% | 0% | 0% | 0% | 0–2% | 1% |
| InnoDB-style, promoted on any re-use | 6–8% | 7–9% | 1% | 16–30% | 30% |
| PostgreSQL-style | 1–2% | 2–3% | -1% | 16–27% | 27–28% |
| PostgreSQL-style without its ring | 1–2% | 2–3% | -1% | 3–4% | 2% |
<!-- /findings:causes -->

## Where InnoDB-style saves

InnoDB-style's disk reads against LRU's with a quarter of the database in
memory, by how many queries use each page, lowest to highest across each
workload's variants.

<!-- findings:uses -->
| Trace | Queries using the page | InnoDB-style vs LRU |
|---|---|---|
| oltp | 1 | +0% |
| oltp | 2–9 | -5% to +3% |
| oltp | 10–99 | -49% to -30% |
| oltp | 100+ | -9% to +2% |
| ranges | 1 | +0% |
| ranges | 2–9 | -6% to -1% |
| ranges | 10–99 | -52% to -33% |
| ranges | 100+ | +0% |
| warehouse | 1 | +0% |
| warehouse | 2–9 | -1% |
| warehouse | 10–99 | -3% to -1% |
| warehouse | 100+ | -2% to +0% |
<!-- /findings:uses -->

## How it was measured

- Traces: `oltp`, `reports`, `ranges` and `warehouse` as committed (seed 7),
  and `analytics` captured locally (its trace is 3 MB). Variants with seeds 11
  and 23 for all five, and with the user skew at 0.9 and 1.3 for the first
  three (`capture.py --seed`, `--param`). `findings.py` captures them.
- Pools of an eighth, a quarter and half of each database, read-ahead off, so
  each number is the policy alone.
- The changed policies are engine settings, checked against the independent
  model like the policies themselves (`verify/compare.py`, `verify/fuzz.py`).
  `findings.py` also checks that the model reads exactly what the engine does
  on the start of `analytics`, whose long joins the other checks' traces don't
  have, for InnoDB-style, PostgreSQL-style and the three newer policies.
- "LRU needs" is exact: the smallest pool in which LRU reads no more, from one
  pass over the trace, checked against the engine at every size.
- The engine's LRU reads within 0.1% of SQLite's own page cache from 256 pages
  up (`capture/tests/test_sqlite_cache.py`).

## Sources

What each piece follows, and where it differs. The independent model checks
that the engine follows these rules, not that the rules match the real system.

| Piece | Follows | Where it differs here |
|---|---|---|
| PostgreSQL-style | PostgreSQL's clock sweep and bulk-read ring ([freelist.c](https://doxygen.postgresql.org/freelist_8c_source.html)) | The ring is a quarter of the pool (PostgreSQL 16 and 17: 32 frames; 18: larger; at most an eighth of shared_buffers) and lasts one query, not one scan. |
| InnoDB-style | InnoDB's midpoint insertion ([MySQL 8.4 manual](https://dev.mysql.com/doc/refman/8.4/en/innodb-buffer-pool.html), `buf0lru.cc`) | Split from the first page with an exact boundary; a new page becomes the old head; every young hit moves up; "a later query" stands in for `innodb_old_blocks_time`'s one second. |
| SIEVE | Zhang et al., [NSDI 2024](https://www.usenix.org/conference/nsdi24/presentation/zhang-yazhuo), Algorithm 1 | The hand passes over the pinned page. |
| S3-FIFO | Yang et al., [SOSP 2023](https://doi.org/10.1145/3600006.3613147), Algorithm 1, and the authors' [libCacheSim](https://github.com/1a1a11a/libCacheSim) | One eviction per miss, as in libCacheSim. `move=1` follows the authors' [note](https://blog.junchengyang.com/system/cache/2023/08/01/s3fifo) that one bit often suits block storage. |
| ARC | Megiddo and Modha, [FAST 2003](https://www.usenix.org/conference/fast-03/arc-self-tuning-low-overhead-replacement-cache) | The target `p` is a double, as in libCacheSim. When the list REPLACE picks has only the pinned page, the other list gives the victim. |
| Read-ahead | Linux's read-ahead and InnoDB's [linear read-ahead](https://dev.mysql.com/doc/refman/8.4/en/innodb-performance-read_ahead.html) | A stand-in, at most a quarter of the pool or 8 pages; `verify/linux_readahead.py` shows what Linux does on the machine running it. Off for the numbers above. |
| Drives | Samsung 990 PRO datasheet (Rev 1.0, 2022); Oracle's spec for its 8 TB 7,200 rpm drive (E64598, 2015) | One figure set per drive; no operating-system file cache, so every miss reaches the drive. |
| Capture | SQLite's [file format](https://www.sqlite.org/fileformat2.html) and [opcodes](https://www.sqlite.org/opcode.html) | Full scans are found by a heuristic over each query's bytecode. A short read of the file header (the change counter) is logged as a read of page 1. |
| Workloads | Written for this project; no published benchmark | Each scenario's header says what it runs and leaves out. |

## Limits

- The workloads were written for this project and follow no published
  benchmark; each scenario's header says what it runs and what it leaves out.
  The findings hold across these workloads and their variants, not for
  databases in general.
- InnoDB-style and PostgreSQL-style are models of those systems' eviction, not
  the systems themselves.
<!-- findings:limit -->
- InnoDB-style's rule that only a later query moves an old page up changes no read on `oltp`, `reports` and `ranges` (`innodb:promote=any` reads the same), and under 0.2% of LRU's reads on `warehouse`: within a query, SQLite re-reads at most 45 pages on the first three and 459 on `warehouse`. On `analytics`, whose joins re-read 4,210 pages within a query, the rule helps with a quarter of the database in memory (12–15% fewer reads than LRU, 9–10% without it) but not consistently with half (27–35%, 30% without it). Neither is MySQL's `innodb_old_blocks_time`, which counts a second, not a query.
<!-- /findings:limit -->
- Disk reads only. The time model is a simple drive model, so no claims rest
  on it.
