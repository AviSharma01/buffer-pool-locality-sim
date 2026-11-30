"""An independent model of the engine, for checking it.

Written from a written description of the rules (below), never from the
engine's code, so a mistake in the engine shows up as a disagreement instead of
being copied. The six policies were written by a reviewer that had not seen the
engine's code; the pricing and read-ahead rules were added later from the same
description. SIEVE, S3-FIFO and ARC were added later, from their papers and
libCacheSim's code, again not from the engine's. So this model checks that the
engine follows the rules; it cannot show that the rules match real systems.
What each rule follows, and where it differs, is in FINDINGS.md (Sources).

Rules, in brief:

- Accesses come from the captured trace. A write folds into the latest read of
  the same page in its query; a write with no earlier read is "fresh": a miss on
  it fills a frame with no disk read.
- Disk time: a read request costs a fixed part plus one transfer per page. The
  fixed part is a full request after a jump (backwards, or the first read), or,
  further on from the last page read, an overhead plus the skipped pages'
  transfer (never more than a full request). A dirty eviction is a separate
  write request and does not move the read stream.
- Read-ahead: a miss that continues its table or index (that object's previous
  access was the page before) reads the following pages of the same object, up
  to min(8, frames // 4), stopping at another object, a free page or a cached
  page, in the same request. PostgreSQL-style triggers on any scan miss and caps
  a big scan at its ring size minus one. Optimal never reads ahead.
- While a request reads ahead, the page it was made for is pinned: no policy
  evicts it (Clock and the PostgreSQL sweep pass over it untouched). LRU then
  counts that page as used, so the pages read ahead with it are older; FIFO
  keeps arrival order. A frame sits in PostgreSQL's ring at most once.
- Scans come from the trace's `scans` list, which the capture works out from
  SQLite's bytecode; the plan text is not read.
- Settings, as `name:key=value`: `pg:ring=off` gives PostgreSQL-style no ring
  (a big scan sweeps and counts like any access, and its read-ahead is not
  capped); `innodb:old=N` makes the old part N% of the list, rounded, at least
  one page; `innodb:promote=any` promotes an old page on any use after its
  first, in the same query or not.
- SIEVE (`sieve`; NSDI 2024, Algorithm 1): one queue; a miss enters at the head
  unvisited; a hit sets the visited bit and moves nothing. To evict, the hand
  (at first the tail) walks towards the head, clearing set bits and wrapping
  from the head to the tail, and evicts the first unvisited page; it then
  points at the page in front of that one, or the tail if there is none.
- S3-FIFO (`s3fifo`, `s3fifo:move=1`; SOSP 2023, Algorithm 1, and libCacheSim's
  S3FIFO.c): a small queue of max(1, frames // 10) pages, a main queue of the
  rest and a ghost FIFO of at most frames * 9 // 10 page ids. A miss whose id
  is in the ghost enters main's head (the entry is removed), else small's
  head, at frequency 0; a hit adds one, up to 3. The ghost is checked before
  evicting. Each miss evicts one page: from main if it holds more than its
  share or small has no evictable page, else from small. Small's oldest page
  moves to main's head at frequency 0 if it has `move` hits (default 2) and the
  next is tried (main may grow past its share), else it leaves and its id
  joins the ghost (the oldest id drops out); if small runs out, main evicts.
  Main's oldest page goes back to its head with one less if its frequency is
  above 0, else it leaves (not to the ghost).
- ARC (`arc`; FAST 2003 Fig. 4): LRU lists T1, T2 (cached) and B1, B2 (ghosts);
  the target p is a double, as in libCacheSim's ARC.c: it starts at 0, a miss
  in B1 makes it min(p + max(|B2| / |B1|, 1), frames) and one in B2
  max(p - max(|B1| / |B2|, 1), 0), in that order of operations. A hit moves
  the page to T2's MRU end. After a miss in B1 or B2, REPLACE runs and the
  page goes to T2's MRU end. Any other miss with a full pool: if |T1| + |B1| = frames, B1's
  LRU page is dropped and REPLACE runs, or, if B1 is empty, T1's LRU page is
  evicted with no ghost; else, if the four lists hold 2 * frames pages, B2's
  LRU page is dropped, and REPLACE runs; the page goes to T1's MRU end. REPLACE
  evicts T1's LRU page to B1's MRU end if T1 is not empty and |T1| > p, or
  |T1| = p (compared as doubles) and the page was in B2; else T2's LRU page to B2. The
  lookup, the change to p and the ghost drop come before REPLACE.
- SIEVE, S3-FIFO and ARC with read-ahead: a page read ahead enters as a miss
  would, but its first hit only counts it used (no visited bit, no frequency,
  no move to T2); `done` does nothing, so the page asked for stays older than
  the pages read ahead with it. The pinned page is left as it is: SIEVE's hand
  passes it without clearing its bit, and S3-FIFO and ARC take the oldest
  other page of the queue or list; if REPLACE's list has no other page, ARC
  evicts the other list's LRU page into that list's ghost.
"""

from __future__ import annotations

import functools
import gzip
import json
from pathlib import Path

# Milliseconds: hit, read request (R), near request (O), write request (W),
# one page's transfer (T). From the datasheets cited in sim/src/storage.rs.
PROFILES = {
    "ssd": {"hit": 0.0001, "R": 0.044, "O": 0.044, "W": 0.012, "T": 0.0006},
    "hdd": {"hit": 0.0001, "R": 12.7, "O": 0.2, "W": 13.2, "T": 0.02},
}


def load(path: Path | str) -> tuple[dict, list[list[list]], dict[int, str]]:
    """The trace, its queries as [page, dirty, scan_size, fresh] accesses, and
    each page's owning table or index. Kept per file and modification time,
    since a sweep check replays one trace many times; nothing changes them."""
    path = Path(path)
    return _load(path, path.stat().st_mtime_ns)


@functools.lru_cache(maxsize=4)
def _load(path: Path, _mtime: int) -> tuple[dict, list[list[list]], dict[int, str]]:
    raw = gzip.decompress(path.read_bytes()) if path.suffix == ".gz" else path.read_bytes()
    t = json.loads(raw.decode("utf-8"))
    owner = {p["page"]: p["object"] for p in t["pages"] if p["object"] is not None}
    size: dict[str, int] = {}
    for o in owner.values():
        size[o] = size.get(o, 0) + 1
    queries = []
    for q in t["queries"]:
        scanned = q["scans"]
        accesses: list[list] = []
        for op, p in q["io"]:
            earlier = [a for a in accesses if a[0] == p]
            if op == "w" and earlier:
                earlier[-1][1] = True
            else:
                o = owner.get(p)
                accesses.append([p, op == "w", size[o] if o in scanned else None, op == "w"])
        queries.append(accesses)
    return t, queries, owner


# Each policy: load / hit / victim, plus read-ahead hooks (ra, triggers, cap,
# done). Arguments: p page, q query index, pos access position, scan scan size
# or None. victim never returns `pinned`: the page whose read is in progress;
# `incoming` is the page the frame is for.


class LRU:
    def __init__(s, n):
        s.order = []

    def ra(s, p, q, pos, scan):
        s.load(p, q, pos, scan)

    def triggers(s, scan, cont):
        return cont

    def cap(s, scan, k):
        return k

    def hit(s, p, q, pos, scan):
        s.order.remove(p)
        s.order.append(p)

    def load(s, p, q, pos, scan):
        s.order.append(p)

    def done(s, p):
        # The page asked for is used once its read finishes; pages read
        # ahead with it have not been used, so they stay older.
        s.order.remove(p)
        s.order.append(p)

    def victim(s, q, pos, scan, pinned=None, incoming=None):
        p = next(x for x in s.order if x != pinned)
        s.order.remove(p)
        return p


class FIFO(LRU):
    def hit(s, p, q, pos, scan):
        pass

    def done(s, p):
        pass


class Clock:
    def __init__(s, n):
        s.n = n
        s.slots = [None] * n
        s.ref = {}
        s.hand = 0

    def ra(s, p, q, pos, scan):
        s.load(p, q, pos, scan)
        s.ref[p] = 0

    def triggers(s, scan, cont):
        return cont

    def cap(s, scan, k):
        return k

    def hit(s, p, q, pos, scan):
        s.ref[p] = 1

    def load(s, p, q, pos, scan):
        s.slots[s._slot] = p
        s.ref[p] = 1

    def place(s, slot):
        s._slot = slot

    def victim(s, q, pos, scan, pinned=None, incoming=None):
        while True:
            p = s.slots[s.hand]
            slot = s.hand
            s.hand = (s.hand + 1) % s.n
            if p == pinned:
                continue
            if s.ref[p]:
                s.ref[p] = 0
            else:
                s._slot = slot
                del s.ref[p]
                return p


class PG:
    """Usage 1 on load, +1 per hit up to 5 (but a page read ahead is first used
    with its read's own pin, which adds nothing); clock sweep; a scan bigger than a
    quarter of the pool cycles through a ring of max(1, n // 4) frames."""

    def __init__(s, n, ring="on"):
        if ring not in ("on", "off"):
            raise ValueError(f"pg ring must be on or off, got {ring!r}")
        s.ring_on = ring == "on"
        s.n = n
        s.slots = [None] * n
        s.u = {}
        s.hand = 0
        s.ringlen = max(1, n // 4)
        s.ring = []
        s.rq = None
        s.rpos = -1
        s.unused = set()

    def ra(s, p, q, pos, scan):
        s.load(p, q, pos, scan)
        s.unused.add(p)

    def triggers(s, scan, cont):
        return scan is not None

    def big(s, scan):
        return s.ring_on and scan is not None and scan > s.n // 4

    def cap(s, scan, k):
        return min(k, s.ringlen - 1) if s.big(scan) else k

    def _ring(s, q, scan):
        if s.rq is not None and s.rq != q:
            s.ring = [None] * s.ringlen
            s.rpos = -1
            s.rq = None
        if not s.ring:
            s.ring = [None] * s.ringlen
        big = s.big(scan)
        if big:
            s.rq = q
        return big

    def hit(s, p, q, pos, scan):
        ring = s._ring(q, scan)
        if p in s.unused:  # first use of a page read ahead: its read's own pin
            s.unused.discard(p)
        elif ring:
            s.u[p] = max(s.u[p], 1)
        else:
            s.u[p] = min(5, s.u[p] + 1)

    def place(s, slot):
        s._slot = slot

    def load(s, p, q, pos, scan):
        s.slots[s._slot] = p
        s.u[p] = 1
        s.unused.discard(p)
        if s._ring(q, scan):
            s.rpos = (s.rpos + 1) % s.ringlen
            if s.ring[s.rpos] != s._slot:
                # One slot per frame: a frame the sweep found moves here.
                s.ring = [None if x == s._slot else x for x in s.ring]
                s.ring[s.rpos] = s._slot

    def victim(s, q, pos, scan, pinned=None, incoming=None):
        if s._ring(q, scan):
            slot = s.ring[(s.rpos + 1) % s.ringlen]
            if slot is not None and s.slots[slot] != pinned and s.u[s.slots[slot]] <= 1:
                p = s.slots[slot]
                del s.u[p]
                s._slot = slot
                return p
        while True:
            slot = s.hand
            p = s.slots[slot]
            s.hand = (s.hand + 1) % s.n
            if p == pinned:
                continue
            if s.u[p] == 0:
                del s.u[p]
                s._slot = slot
                return p
            s.u[p] -= 1


class InnoDB:
    """One list, head to tail; new pages enter at the head of the old part
    (about 3/8 of the list, or old=N%); a hit in a later query (or, with
    promote=any, any hit after the first use) promotes an old page.
    A page read ahead counts as not used until its first hit."""

    def __init__(s, n, old=None, promote="later"):
        if old is not None and not (str(old).isdigit() and 5 <= int(old) <= 95):
            raise ValueError(f"innodb old must be 5 to 95, got {old!r}")
        if promote not in ("later", "any"):
            raise ValueError(f"innodb promote must be later or any, got {promote!r}")
        s.pct = None if old is None else int(old)
        s.any = promote == "any"
        s.l = []
        s.lq = {}

    def oldlen(s, L):
        n = (L * 3 + 4) // 8 if s.pct is None else (L * s.pct + 50) // 100
        return min(L, max(min(L, 1), n))

    def triggers(s, scan, cont):
        return cont

    def cap(s, scan, k):
        return k

    def ra(s, p, q, pos, scan):
        s.load(p, q, pos, scan)
        s.lq[p] = None

    def hit(s, p, q, pos, scan):
        L = len(s.l)
        boundary = L - s.oldlen(L)
        i = s.l.index(p)
        if i >= boundary and s.lq[p] is None:
            s.lq[p] = q
            return
        if i < boundary or q != s.lq[p] or s.any:
            s.l.remove(p)
            s.l.insert(0, p)

    def load(s, p, q, pos, scan):
        L = len(s.l) + 1
        s.l.insert(L - s.oldlen(L), p)
        s.lq[p] = q

    def victim(s, q, pos, scan, pinned=None, incoming=None):
        i = max(i for i, x in enumerate(s.l) if x != pinned)
        return s.l.pop(i)


class OPT:
    def __init__(s, n, nxt):
        s.nxt = nxt
        s.f = {}

    def triggers(s, scan, cont):
        return False

    def cap(s, scan, k):
        return 0

    def hit(s, p, q, pos, scan):
        s.f[p] = s.nxt[pos]

    def load(s, p, q, pos, scan):
        s.f[p] = s.nxt[pos]

    def victim(s, q, pos, scan, pinned=None, incoming=None):
        p = max((k for k in s.f if k != pinned), key=lambda k: s.f[k])
        del s.f[p]
        return p


class FirstUse:
    """Shared by SIEVE, S3-FIFO and ARC: a page read ahead enters as a miss
    would, and its first hit only counts it used. Subclasses give add (a
    page enters) and use (a counted hit)."""

    def triggers(s, scan, cont):
        return cont

    def cap(s, scan, k):
        return k

    def done(s, p):
        pass

    def ra(s, p, q, pos, scan):
        s.load(p, q, pos, scan)
        s.unused.add(p)

    def hit(s, p, q, pos, scan):
        if p in s.unused:
            s.unused.remove(p)
        else:
            s.use(p)

    def load(s, p, q, pos, scan):
        s.unused.discard(p)
        s.add(p)


class Sieve(FirstUse):
    def __init__(s, n):
        s.q = []  # tail (oldest) first, head last
        s.vis = {}
        s.hand = 0  # an index into q; the tail stands for the paper's NULL
        s.unused = set()

    def use(s, p):
        s.vis[p] = 1

    def add(s, p):
        s.q.append(p)
        s.vis[p] = 0

    def victim(s, q, pos, scan, pinned=None, incoming=None):
        i = s.hand
        while s.q[i] == pinned or s.vis[s.q[i]]:
            if s.q[i] != pinned:
                s.vis[s.q[i]] = 0
            i = (i + 1) % len(s.q)
        p = s.q.pop(i)
        del s.vis[p]
        # The page in front of p now has p's index; past the head, the tail.
        s.hand = i if i < len(s.q) else 0
        return p


class S3FIFO(FirstUse):
    def __init__(s, n, move="2"):
        if move not in ("1", "2"):
            raise ValueError(f"s3fifo move must be 1 or 2, got {move!r}")
        s.move = int(move)
        s.mcap = n - max(1, n // 10)
        s.gcap = n * 9 // 10
        s.small, s.main, s.ghost = {}, {}, {}  # oldest first
        s.freq = {}
        s.unused = set()
        s.seen = None

    def _ghost(s, p):
        # Looked up once per incoming page, before any eviction, so evicting
        # cannot push its entry out first (libCacheSim's S3FIFO_find).
        if s.seen is None or s.seen[0] != p:
            s.seen = (p, p in s.ghost)
            s.ghost.pop(p, None)
        return s.seen[1]

    def use(s, p):
        s.freq[p] = min(s.freq[p] + 1, 3)

    def add(s, p):
        (s.main if s._ghost(p) else s.small)[p] = None
        s.freq[p] = 0
        s.seen = None

    def victim(s, q, pos, scan, pinned=None, incoming=None):
        s._ghost(incoming)
        while True:
            m = next((x for x in s.main if x != pinned), None)
            t = next((x for x in s.small if x != pinned), None)
            assert m is not None or t is not None, "only the pinned page is cached"
            if m is not None and (len(s.main) > s.mcap or t is None):
                return s._evict_main(pinned)
            while t is not None:
                del s.small[t]
                if s.freq[t] < s.move:
                    del s.freq[t]
                    if s.gcap:
                        s.ghost[t] = None
                        if len(s.ghost) > s.gcap:
                            del s.ghost[next(iter(s.ghost))]
                    return t
                s.main[t] = None
                s.freq[t] = 0
                t = next((x for x in s.small if x != pinned), None)

    def _evict_main(s, pinned):
        while True:
            m = next(x for x in s.main if x != pinned)
            del s.main[m]
            if not s.freq[m]:
                del s.freq[m]
                return m
            s.main[m] = None
            s.freq[m] -= 1


class ARC(FirstUse):
    def __init__(s, n):
        s.c = n
        s.p = 0.0
        s.t1, s.t2, s.b1, s.b2 = {}, {}, {}, {}  # LRU first
        s.unused = set()
        s.seen = None

    def _case(s, x):
        # Worked out once per incoming page, before REPLACE: which ghost (if
        # any) holds it, adapting p and taking it out of that ghost.
        if s.seen is None or s.seen[0] != x:
            case = None
            if x in s.b1:
                s.p = min(s.p + max(len(s.b2) / len(s.b1), 1.0), float(s.c))
                del s.b1[x]
                case = "b1"
            elif x in s.b2:
                s.p = max(s.p - max(len(s.b1) / len(s.b2), 1.0), 0.0)
                del s.b2[x]
                case = "b2"
            s.seen = (x, case)
        return s.seen[1]

    def use(s, p):
        if p in s.t1:
            del s.t1[p]
        else:
            del s.t2[p]
        s.t2[p] = None

    def add(s, p):
        (s.t1 if s._case(p) is None else s.t2)[p] = None
        s.seen = None

    def victim(s, q, pos, scan, pinned=None, incoming=None):
        case = s._case(incoming)
        if case is None:
            l1 = len(s.t1) + len(s.b1)
            if l1 == s.c and not s.b1:
                p = next(x for x in s.t1 if x != pinned)
                del s.t1[p]
                return p
            if l1 == s.c:
                del s.b1[next(iter(s.b1))]
            elif l1 + len(s.t2) + len(s.b2) == 2 * s.c:
                del s.b2[next(iter(s.b2))]
        return s._replace(case == "b2", pinned)

    def _replace(s, in_b2, pinned):
        t1 = len(s.t1)
        first = [(s.t1, s.b1), (s.t2, s.b2)]
        if not (t1 >= 1 and (t1 > s.p or (in_b2 and t1 == s.p))):
            first.reverse()
        for t, b in first:
            p = next((x for x in t if x != pinned), None)
            if p is not None:
                del t[p]
                b[p] = None
                return p
        raise AssertionError("only the pinned page is cached")


POLICIES = {
    "lru": LRU,
    "fifo": FIFO,
    "clock": Clock,
    "pg": PG,
    "innodb": InnoDB,
    "sieve": Sieve,
    "s3fifo": S3FIFO,
    "arc": ARC,
}


def make(policy: str, frames: int, nxt: list) -> object:
    """A policy from its id, `name` or `name:key=value:...`."""
    name, *settings = policy.split(":")
    kwargs = {}
    for setting in settings:
        key, eq, value = setting.partition("=")
        if not eq or key in kwargs:
            raise ValueError(f"bad or repeated setting {setting!r} in {policy!r}")
        kwargs[key] = value
    if name == "opt" and not kwargs:
        return OPT(frames, nxt)
    if name not in POLICIES or (kwargs and name not in ("pg", "innodb", "s3fifo")):
        raise ValueError(f"unknown policy {policy!r}")
    return POLICIES[name](frames, **kwargs)


def read_ahead_cap(setting: str, frames: int) -> int:
    """auto: min(8, frames // 4); off: 0; a number N: min(N, frames // 4)."""
    if setting == "off":
        return 0
    return min(8 if setting == "auto" else int(setting), frames // 4)


def run(
    path: Path | str, policy: str, frames: int, storage: str = "ssd", read_ahead: str = "auto"
) -> dict:
    """Replay a trace; returns counts and time named as in the engine's summary."""
    _, queries, owner = load(path)
    c = PROFILES[storage]
    flat = [(qi, a) for qi, q in enumerate(queries) for a in q]
    nxt = [float("inf")] * len(flat)
    seen: dict[int, int] = {}
    for i in range(len(flat) - 1, -1, -1):
        p = flat[i][1][0]
        nxt[i] = seen.get(p, float("inf"))
        seen[p] = i
    P = make(policy, frames, nxt)
    K = read_ahead_cap(read_ahead, frames)
    res: dict[int, int] = {}
    dirty: dict[int, bool] = {}
    last = None
    streams: dict[str, int] = {}
    waiting: set[int] = set()
    m = dict.fromkeys(
        [
            "hits",
            "next_page_reads",
            "ahead_reads",
            "jump_reads",
            "fresh_pages",
            "dirty_evictions",
            "pages_read_ahead",
            "read_ahead_hits",
            "read_ahead_unused",
            "read_requests",
        ],
        0,
    )
    m["total_ms"] = 0.0
    # how often each page was read from disk, for breakdowns
    reads_by_page: dict[int, int] = {}
    m["reads_by_page"] = reads_by_page
    used = [0]

    def make_room(q, pos, scan, incoming, pinned=None):
        if used[0] < frames:
            if hasattr(P, "place"):
                P.place(used[0])
            used[0] += 1
        else:
            v = P.victim(q, pos, scan, pinned, incoming=incoming)
            del res[v]
            if dirty.pop(v):
                m["dirty_evictions"] += 1
                m["total_ms"] += c["W"] + c["T"]
            if v in waiting:
                waiting.discard(v)
                m["read_ahead_unused"] += 1

    for pos, (qi, (p, w, scan, fresh)) in enumerate(flat):
        o = owner.get(p)
        cont = o is not None and streams.get(o) == p - 1
        if o is not None:
            streams[o] = p
        if p in res:
            m["hits"] += 1
            m["total_ms"] += c["hit"]
            dirty[p] = dirty[p] or w
            if p in waiting:
                waiting.discard(p)
                m["read_ahead_hits"] += 1
            P.hit(p, qi, pos, scan)
            continue
        make_room(qi, pos, scan, p)
        res[p] = 1
        dirty[p] = w
        P.load(p, qi, pos, scan)
        if fresh:
            m["fresh_pages"] += 1
            continue
        reads_by_page[p] = reads_by_page.get(p, 0) + 1
        if last is not None and p == last + 1:
            m["next_page_reads"] += 1
            fixed = min(c["O"], c["R"])
        elif last is not None and p > last:
            m["ahead_reads"] += 1
            fixed = min(c["O"] + (p - last - 1) * c["T"], c["R"])
        else:
            m["jump_reads"] += 1
            fixed = c["R"]
        extra = []
        k = P.cap(scan, K)
        if k > 0 and o is not None and P.triggers(scan, cont):
            r = p + 1
            while len(extra) < k and owner.get(r) == o and r not in res:
                make_room(qi, pos, scan, r, pinned=p)
                res[r] = 1
                dirty[r] = False
                P.ra(r, qi, pos, scan)
                waiting.add(r)
                extra.append(r)
                r += 1
            assert p in res, (
                f"read-ahead evicted the page it read for: {path} {policy} {frames} {pos}"
            )
            if hasattr(P, "done"):
                P.done(p)
        m["pages_read_ahead"] += len(extra)
        m["read_requests"] += 1
        m["total_ms"] += fixed + (1 + len(extra)) * c["T"]
        last = p + len(extra)
    m["dirty_at_end"] = sum(1 for v in dirty.values() if v)
    return m
