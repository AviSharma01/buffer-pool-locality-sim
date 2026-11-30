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
pictures from the built pages themselves (Playwright, light and dark).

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
]

# What the pages load from Google Fonts today; the build refuses to run if the
# templates change, so a new font can't slip through unhosted.
GOOGLE_FONTS = (
    '<link rel="preconnect" href="https://fonts.googleapis.com">\n'
    '<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>\n'
    '<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Bricolage+Grotesque'
    ":opsz,wght@12..96,600&family=Geist:wght@400;500&family=Geist+Mono:wght@400;500"
    '&display=swap">\n'
)
# Latin only, as Google serves it to an English page; other characters fall
# back to the system font, as they do now.
LATIN = (
    "U+0000-00FF,U+0131,U+0152-0153,U+02BB-02BC,U+02C6,U+02DA,U+02DC,U+0304,U+0308,U+0329,"
    "U+2000-206F,U+20AC,U+2122,U+2191,U+2193,U+2212,U+2215,U+FEFF,U+FFFD"
)
FONT_FACES = [
    # family, file, weight
    ("Bricolage Grotesque", "bricolage-grotesque.woff2", "200 800"),
    ("Geist", "geist-400.woff2", "400"),
    ("Geist", "geist-500.woff2", "500"),
    ("Geist Mono", "geist-mono-400.woff2", "400"),
    ("Geist Mono", "geist-mono-500.woff2", "500"),
]
FONT_LICENCES = ["OFL-bricolage-grotesque.txt", "OFL-geist.txt", "OFL-geist-mono.txt"]
THEMES = ("light", "dark")

SCRIPT = re.compile(r"<script(?P<attrs>[^>]*)>(?P<body>.*?)</script>", re.S)
STYLE = re.compile(r"<style>(?P<body>.*?)</style>", re.S)
CHARSET = '<meta charset="utf-8">\n'
SLOT = re.compile(r"\{\{(\w+)\}\}")


def font_css(prefix: str) -> str:
    """@font-face rules for the hosted fonts; prefix leads from the page to /fonts."""
    return "".join(
        f'@font-face{{font-family:"{family}";font-style:normal;font-weight:{weight};'
        f'font-display:swap;src:url({prefix}fonts/{file}) format("woff2");'
        f"unicode-range:{LATIN}}}\n"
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


def fill(template: str, slots: dict[str, str]) -> str:
    """Fill every {{name}}; refuse a slot left empty or a name not in the template."""
    names = set(SLOT.findall(template))
    if names != set(slots):
        raise ValueError(
            f"front page slots differ: template {sorted(names)}, given {sorted(slots)}"
        )
    return SLOT.sub(lambda m: slots[m[1]], template)


def front_page(sizes: dict[int, tuple[int, int]]) -> str:
    """The front page; sizes are each stop's preview width and height."""
    numbers = json.loads(NUMBERS.read_text(encoding="utf-8"))
    stops = "\n".join(
        f"""    <li class="stop">
      <div>
        <p class="n">{i} · {html.escape(s.title)}</p>
        <h3>{html.escape(s.question)}</h3>
        <p>{html.escape(s.answer)}</p>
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
    sizes = take_previews(out)
    (out / "index.html").write_text(lock(front_page(sizes), ""), encoding="utf-8")
    return sorted(p for p in out.rglob("*") if p.is_file())


def main() -> None:
    files = build()
    size = sum(f.stat().st_size for f in files)
    print(f"{len(files)} files, {size / 1e6:.1f} MB -> {OUT.relative_to(REPO)}/")


if __name__ == "__main__":
    main()
