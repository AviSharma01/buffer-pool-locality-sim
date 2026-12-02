"""Build the hosted demo into _site/: a front page, and the viewer and sweep
pages for the committed traces, made by the release engine exactly as the CLI
makes them, then hardened for the web.

    python site/build_site.py           # builds the release engine first
    python site/check_site.py           # then check what was built

Per page:
- hosted names: a names block (`<script id="labels">`) gives the page its
  professional title and wording; the CLI's pages carry none;
- the Google Fonts links are replaced by the font files in site/fonts/, so a
  visitor's browser asks no other site for anything;
- a Content-Security-Policy lets only the page's own scripts and styles run
  (by their SHA-256), fonts and images come only from the site, and nothing
  else is fetched, framed or submitted.

The front page (site/index.html) takes its headline numbers from
site/headline.json, which verify/findings.py writes and checks, and its preview
pictures from the built pages themselves (Playwright, light and dark). The grid
page (site/grid.html) takes its numbers and its sentence from site/grid.json,
written and checked the same way.

The local tool is unchanged: pages the CLI writes keep their names and still
load Google Fonts.
"""

from __future__ import annotations

import base64
import functools
import hashlib
import html
import http.server
import json
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "verify"))
import compare  # noqa: E402

OUT = REPO / "_site"
FONTS = HERE / "fonts"
FRONT = HERE / "index.html"
NUMBERS = HERE / "headline.json"
GRID = HERE / "grid.html"
GRID_NUMBERS = HERE / "grid.json"
REPO_URL = "https://github.com/AviSharma01/buffer-pool-locality-sim"


@dataclass(frozen=True)
class Page:
    name: str  # folder on the site
    kind: str  # "viewer" or "sweep"
    trace: str  # committed trace, relative to traces/
    label: str  # its title on the site
    about: str  # one line in the front page's list


PAGES = [
    Page(
        "shop",
        "viewer",
        "shop.trace.json",
        "Online store, one session",
        "Nine queries, every policy, step by step",
    ),
    Page(
        "checkout",
        "viewer",
        "checkout.trace.json",
        "Checkout, write-heavy",
        "Orders placed and stock updated, step by step",
    ),
    Page(
        "reports",
        "sweep",
        "reports.trace.json.gz",
        "Online store with reporting",
        "Store queries plus periodic full-table reports",
    ),
    Page(
        "oltp",
        "sweep",
        "oltp.trace.json.gz",
        "Online store (OLTP)",
        "Store queries alone: lookups and short scans",
    ),
    Page(
        "ranges",
        "sweep",
        "ranges.trace.json.gz",
        "Range scans",
        "Short range queries over an index",
    ),
    Page(
        "warehouse",
        "sweep",
        "warehouse.trace.json.gz",
        "Order entry (OLTP)",
        "New orders, payments, deliveries and stock checks",
    ),
]
VIEWER_FRAMES = "8"


@dataclass(frozen=True)
class Stop:
    """A stop on the front page: a question, its answer, and a preview of the
    page it opens, taken from the built page at that address."""

    title: str
    question: str
    answer: str
    go: str
    href: str  # relative to the site
    shot: str  # element of the page to picture


STOPS = [
    Stop(
        "Watch one query",
        "What does a full-table report do to the cache?",
        "The report reads every order and pushes LRU's busy pages out, so the next lookup "
        "misses three pages it had hit again and again. PostgreSQL-style's scan ring keeps them.",
        "Open the replay",
        "shop/#step=32&open=lru&with=pg",
        "#pools",
    ),
    Stop(
        "How much memory?",
        "How much memory does each policy need?",
        "Disk reads at every buffer-pool size for an online store with reporting, "
        "and the memory LRU needs to match the best.",
        "Open the memory curve",
        "reports/",
        "#chart",
    ),
    Stop(
        "Change the workload",
        "When do the scans matter?",
        "Run the sales report more or less often and make a few users busier. The more often "
        "reports scan, the more InnoDB-style saves: {often} fewer disk reads than LRU with one "
        "every 1,000 queries, {rare} with one every 10,000.",
        "Open the grid",
        "grid/",
        "#grid table",
    ),
]

# What the pages load from Google Fonts today; the build refuses to run if the
# templates change, so a new font can't slip through unhosted.
GOOGLE_FONTS = (
    '<link rel="preconnect" href="https://fonts.googleapis.com">\n'
    '<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>\n'
    '<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Source+Serif+4'
    ":opsz,wght@8..60,400..700&family=Source+Sans+3:wght@400..600&family=Source+Code+Pro"
    ':wght@400..500&display=swap">\n'
)
# Adobe's own WOFF2 releases, unchanged (github.com/adobe-fonts/source-serif,
# source-sans, source-code-pro). Their licence reserves the name "Source", so a
# subset (a modified version) couldn't be served under it; the originals can.
# One variable file each; Source Serif 4 also varies its optical size, so
# headings and text each get their own cut.
FONT_FACES = [
    # family, file, weight
    ("Source Serif 4", "source-serif-4.woff2", "200 900"),
    ("Source Sans 3", "source-sans-3.woff2", "200 900"),
    ("Source Code Pro", "source-code-pro.woff2", "200 900"),
]
FONT_LICENCES = ["OFL-source-serif-4.txt", "OFL-source-sans-3.txt", "OFL-source-code-pro.txt"]
THEMES = ("light", "dark")

SCRIPT = re.compile(r"<script(?P<attrs>[^>]*)>(?P<body>.*?)</script>", re.S)
STYLE = re.compile(r"<style>(?P<body>.*?)</style>", re.S)
CHARSET = '<meta charset="utf-8">\n'
SLOT = re.compile(r"\{\{(\w+)\}\}")


def font_css(prefix: str) -> str:
    """@font-face rules for the hosted fonts; prefix leads from the page to /fonts."""
    return "".join(
        f'@font-face{{font-family:"{family}";font-style:normal;font-weight:{weight};'
        f'font-display:swap;src:url({prefix}fonts/{file}) format("woff2")}}\n'
        for family, file, weight in FONT_FACES
    )


def digest(text: str) -> str:
    return "'sha256-" + base64.b64encode(hashlib.sha256(text.encode()).digest()).decode() + "'"


def runs_as_code(attrs: str) -> bool:
    """A script element the browser executes: anything but a JSON data block."""
    return 'type="application/json"' not in attrs


def policy(page: str) -> str:
    """The Content-Security-Policy for a page: its own scripts and styles only."""
    scripts = [digest(m["body"]) for m in SCRIPT.finditer(page) if runs_as_code(m["attrs"])]
    styles = [digest(m["body"]) for m in STYLE.finditer(page)]
    parts = [
        "default-src 'none'",
        "script-src " + (" ".join(scripts) or "'none'"),
        "style-src " + (" ".join(styles) or "'none'"),
        "font-src 'self'",
        "img-src 'self'",
        "base-uri 'none'",
        "form-action 'none'",
    ]
    return "; ".join(parts)


def lock(page: str, prefix: str) -> str:
    """Host the fonts and add the policy. The policy is computed last, from the
    page as served, so every hash matches."""
    if page.count(CHARSET) != 1:
        raise ValueError("the page's head changed: update CHARSET in build_site.py")
    page = page.replace("<style>", "<style>\n" + font_css(prefix), 1)
    meta = f'<meta http-equiv="Content-Security-Policy" content="{policy(page)}">\n'
    return page.replace(CHARSET, CHARSET + meta, 1)


def json_block(data: dict) -> str:
    """JSON a page reads but never runs; '<' escaped so it can't close the tag."""
    return json.dumps(data, ensure_ascii=False).replace("<", "\\u003c")


def harden(page: str, prefix: str, labels: dict | None = None) -> str:
    """An engine-made page, ready for the web: Google Fonts swapped for the
    hosted files, the names block added, then the policy."""
    if page.count(GOOGLE_FONTS) != 1:
        raise ValueError("the page's head changed: update GOOGLE_FONTS in build_site.py")
    if "<script src" in page or '<link rel="stylesheet"' in page.replace(GOOGLE_FONTS, ""):
        raise ValueError("the page loads an outside script or style; the policy allows none")
    page = page.replace(GOOGLE_FONTS, "")
    if labels:
        block = f'<script id="labels" type="application/json">{json_block(labels)}</script>\n'
        page = page.replace("</head>", block + "</head>", 1)
    return lock(page, prefix)


def fill(template: str, slots: dict[str, str], what: str = "front page") -> str:
    """Fill every {{name}}; refuse a slot left empty or a name not in the template."""
    names = set(SLOT.findall(template))
    if names != set(slots):
        raise ValueError(f"{what} slots differ: template {sorted(names)}, given {sorted(slots)}")
    return SLOT.sub(lambda m: slots[m[1]], template)


def front_page(sizes: dict[int, tuple[int, int]]) -> str:
    """The front page; sizes are each stop's preview width and height."""
    numbers = json.loads(NUMBERS.read_text(encoding="utf-8"))
    spans = grid_spans(json.loads(GRID_NUMBERS.read_text(encoding="utf-8")))
    stops = "\n".join(
        f"""    <li class="stop">
      <div>
        <p class="n">{i} · {html.escape(s.title)}</p>
        <h3>{html.escape(s.question)}</h3>
        <p>{html.escape(s.answer.format(**spans))}</p>
        <a class="go" href="{html.escape(s.href)}">{html.escape(s.go)} →</a>
      </div>
      <picture>
        <source srcset="{preview(i, "dark")}" media="(prefers-color-scheme: dark)">
        <img src="{preview(i, "light")}" alt="" width="{sizes[i][0]}" height="{sizes[i][1]}">
      </picture>
    </li>"""
        for i, s in enumerate(STOPS, 1)
    )
    pages = "\n".join(
        f'    <li><a href="{p.name}/"><b>{html.escape(p.label)}</b>'
        f"<span>{html.escape(p.about)}</span></a></li>"
        for p in PAGES
    )
    return fill(
        FRONT.read_text(encoding="utf-8"),
        {
            **{k: html.escape(v) for k, v in numbers.items()},
            "stops": stops,
            "pages": pages,
            "findings": f"{REPO_URL}/blob/main/FINDINGS.md",
            "sources": f"{REPO_URL}/blob/main/FINDINGS.md#sources",
            "repo": REPO_URL,
        },
    )


def span(values: list[int]) -> str:
    """A range of whole percents, written as findings.py writes them."""
    lo, hi = min(values), max(values)
    if lo == hi:
        return f"{lo}%"
    return f"{lo}% to {hi}%" if lo < 0 else f"{lo}–{hi}%"


def grid_spans(data: dict) -> dict[str, str]:
    """The front page's grid stop: InnoDB-style at half the database, with the most
    and the fewest reports."""
    rows = data["cells"]["innodb"]["1/2"]
    return {"often": span([c[0] for c in rows[0]]), "rare": span([c[0] for c in rows[-1]])}


SKEW_WORDS = {"0.9": "users spread out", "1.1": "as captured", "1.3": "a few users dominate"}
POOL_WORDS = {"1/8": "an eighth of the database", "1/4": "a quarter", "1/2": "half"}


def shade(v: int) -> str:
    """The cell's shade class, as the page's script picks it."""
    return f"s{min(10, max(0, round(v / 5)))}"


def grid_detail(data: dict, policy: str, pool: str, every: int, skew: str) -> str:
    """The line under the table for one cell, as the page's script writes it (HTML)."""
    mid, lo, hi = data["cells"][policy][pool][data["every"].index(every)][data["skew"].index(skew)]
    what = f"{-mid}% more pages than LRU" if mid < 0 else f"{mid}% fewer pages than LRU"
    runs = "the same in all three runs" if lo == hi else f"{span([lo, hi])} across the three runs"
    text = html.escape(
        f"Sales report every {every:,} queries, user skew {skew}: "
        f"{data['policies'][policy]} reads {what} ({runs})."
    )
    if (every, skew) == (data["home"]["every"], data["home"]["skew"]):
        text += ' <a href="../reports/">This is the reports workload: see its memory curve</a>'
    return text


def grid_page() -> str:
    """The grid page as built: InnoDB-style at half the database, the reports
    workload's cell picked; the script switches the rest."""
    data = json.loads(GRID_NUMBERS.read_text(encoding="utf-8"))
    policy, pool = "innodb", "1/2"
    home = (data["home"]["every"], data["home"]["skew"])
    rows = []
    for e, row in zip(data["every"], data["cells"][policy][pool], strict=True):
        label = f"every {e:,} queries" if e == data["every"][0] else f"every {e:,}"
        tds = "".join(
            f'<td><button class="cell {shade(mid)}{" home" if (e, k) == home else ""}" '
            f'data-every="{e}" data-skew="{k}" '
            f'aria-pressed="{"true" if (e, k) == home else "false"}">{mid}%</button></td>'
            for k, (mid, _, _) in zip(data["skew"], row, strict=True)
        )
        rows.append(f'      <tr><th scope="row">{label}</th>{tds}</tr>')
    seg = '<button type="button" data-{key}="{value}" aria-pressed="{on}"{extra}>{label}</button>'
    policies = "".join(
        seg.format(
            key="policy", value=p, on=str(p == policy).lower(), extra="", label=html.escape(n)
        )
        for p, n in data["policies"].items()
    )
    pools = "".join(
        seg.format(
            key="pool",
            value=p,
            on=str(p == pool).lower(),
            extra=f' aria-label="{POOL_WORDS[p]}"',
            label=p,
        )
        for p in data["pools"]
    )
    columns = "".join(
        f'<th scope="col">skew {k}<small>{SKEW_WORDS[k]}</small></th>' for k in data["skew"]
    )
    seeds = data["seeds"]
    return fill(
        GRID.read_text(encoding="utf-8"),
        {
            "data": json_block(data),
            "sentence": html.escape(data["sentence"]),
            "policies": policies,
            "pools": pools,
            "columns": columns,
            "rows": "\n".join(rows),
            "detail": grid_detail(data, policy, pool, *home),
            "seeds": ", ".join(map(str, seeds[:-1])) + f" and {seeds[-1]}",
            "findings": f"{REPO_URL}/blob/main/FINDINGS.md",
            "repo": REPO_URL,
        },
        "grid page",
    )


def preview(stop: int, theme: str) -> str:
    return f"previews/stop-{stop}-{theme}.png"


def render(sim: Path, page: Page, work: Path) -> str:
    """The page exactly as the CLI writes it for this trace."""
    out = work / page.name
    frames = VIEWER_FRAMES if page.kind == "viewer" else "sweep"
    cmd = [str(sim), "--trace", str(REPO / "traces" / page.trace), "--policy", "all"]
    subprocess.run([*cmd, "--frames", frames, "--out", str(out)], check=True, capture_output=True)
    found = list(out.rglob("viewer.html" if page.kind == "viewer" else "sweep.html"))
    if len(found) != 1:
        raise RuntimeError(f"{page.name}: expected one page from the engine, found {len(found)}")
    return found[0].read_text(encoding="utf-8")


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args: object) -> None:
        pass


def serve(site: Path) -> http.server.ThreadingHTTPServer:
    """The site over local HTTP, as Pages serves it (the policy applies there)."""
    handler = functools.partial(QuietHandler, directory=str(site))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def png_size(path: Path) -> tuple[int, int]:
    """Its size in CSS pixels: the pictures are taken at 2x."""
    head = path.read_bytes()[16:24]
    return int.from_bytes(head[:4], "big") // 2, int.from_bytes(head[4:], "big") // 2


def take_previews(site: Path) -> dict[int, tuple[int, int]]:
    """Picture each stop's element from the built page, in both themes; return
    each stop's picture size (the light one; both themes lay out the same)."""
    from playwright.sync_api import sync_playwright

    (site / "previews").mkdir()
    server = serve(site)
    base = f"http://127.0.0.1:{server.server_address[1]}/"
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            for theme in THEMES:
                # A narrow window so the element fills its picture; 2x so it stays sharp.
                ctx = browser.new_context(
                    viewport={"width": 900, "height": 900},
                    device_scale_factor=2,
                    color_scheme=theme,
                    reduced_motion="reduce",
                )
                for i, stop in enumerate(STOPS, 1):
                    page = ctx.new_page()
                    page.goto(base + stop.href, wait_until="networkidle")
                    page.evaluate("document.fonts.ready")
                    page.wait_for_timeout(300)
                    page.locator(stop.shot).screenshot(path=str(site / preview(i, theme)))
                    page.close()
                ctx.close()
            browser.close()
    finally:
        server.shutdown()
    return {i: png_size(site / preview(i, "light")) for i in range(1, len(STOPS) + 1)}


def build(out: Path = OUT) -> list[Path]:
    """Write the whole site to out (replacing it) and return the files written."""
    sim = compare.build()
    if out.exists():
        shutil.rmtree(out)
    (out / "fonts").mkdir(parents=True)
    for _, file, _ in FONT_FACES:
        shutil.copyfile(FONTS / file, out / "fonts" / file)
    for file in FONT_LICENCES:
        shutil.copyfile(FONTS / file, out / "fonts" / file)
    with tempfile.TemporaryDirectory() as tmp:
        for page in PAGES:
            (out / page.name).mkdir()
            labels = {"title": page.label, "hosted": True}
            served = harden(render(sim, page, Path(tmp)), "../", labels)
            (out / page.name / "index.html").write_text(served, encoding="utf-8")
    (out / "grid").mkdir()
    (out / "grid" / "index.html").write_text(lock(grid_page(), "../"), encoding="utf-8")
    sizes = take_previews(out)
    (out / "index.html").write_text(lock(front_page(sizes), ""), encoding="utf-8")
    return sorted(p for p in out.rglob("*") if p.is_file())


def main() -> None:
    files = build()
    size = sum(f.stat().st_size for f in files)
    print(f"{len(files)} files, {size / 1e6:.1f} MB -> {OUT.relative_to(REPO)}/")


if __name__ == "__main__":
    main()
