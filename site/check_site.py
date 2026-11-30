"""Check the site site/build_site.py wrote to _site/, before it is published.

    python site/check_site.py           # needs Playwright (verify/requirements.txt)

Files: exactly the expected ones, each within its size limit.
Pages: one Content-Security-Policy each, ahead of every script and style, whose
hashes are exactly those of the page's own scripts and styles; no Google Fonts;
no outside address but the repo's and the SVG namespace.
Browser (Chromium, served over local HTTP as Pages serves it): every page loads
with no errors, no blocked script or style, no request leaving the site, all
five hosted fonts loaded, and its content drawn.

Exits 1 with every problem listed.
"""

from __future__ import annotations

import functools
import http.server
import re
import sys
import threading
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import build_site  # noqa: E402

PAGE_LIMIT = 1_500_000  # bytes; the viewer pages are ~0.5 MB
SITE_LIMIT = 5_000_000
ALLOWED_URLS = (build_site.REPO_URL, "http://www.w3.org/2000/svg")
META = re.compile(r'<meta http-equiv="Content-Security-Policy" content="(?P<policy>[^"]*)">\n')
URL = re.compile(r"https?://[A-Za-z0-9./_#?=&%:+~-]+")


def expected() -> set[str]:
    pages = {f"{p.name}/index.html" for p in build_site.PAGES} | {"index.html"}
    fonts = {f"fonts/{file}" for _, file, _ in build_site.FONT_FACES}
    return pages | fonts | {f"fonts/{file}" for file in build_site.FONT_LICENCES}


def check_files(site: Path) -> list[str]:
    found = {p.relative_to(site).as_posix() for p in site.rglob("*") if p.is_file()}
    problems = [f"unexpected file: {f}" for f in sorted(found - expected())]
    problems += [f"missing file: {f}" for f in sorted(expected() - found)]
    total = 0
    for name in sorted(found & expected()):
        size = (site / name).stat().st_size
        total += size
        if name.endswith(".html") and size > PAGE_LIMIT:
            problems.append(f"{name}: {size:,} bytes, over {PAGE_LIMIT:,}")
    if total > SITE_LIMIT:
        problems.append(f"site is {total:,} bytes, over {SITE_LIMIT:,}")
    return problems


def check_page(name: str, page: str) -> list[str]:
    """The policy is present once, comes first, and matches the page exactly."""
    metas = list(META.finditer(page))
    if len(metas) != 1:
        return [f"{name}: {len(metas)} Content-Security-Policy tags, expected 1"]
    meta = metas[0]
    problems = []
    first = min(i for i in (page.find("<script"), page.find("<style")) if i >= 0)
    if meta.start() > first:
        problems.append(f"{name}: the policy comes after a script or style")
    if meta["policy"] != build_site.policy(page[: meta.start()] + page[meta.end() :]):
        problems.append(f"{name}: the policy's hashes don't match the page's scripts and styles")
    if "fonts.googleapis" in page or "fonts.gstatic" in page:
        problems.append(f"{name}: still loads Google Fonts")
    for url in sorted(set(URL.findall(page))):
        if not url.startswith(ALLOWED_URLS):
            problems.append(f"{name}: outside address {url}")
    return problems


def check_static(site: Path) -> list[str]:
    problems = check_files(site)
    for name in sorted(expected()):
        if name.endswith(".html") and (site / name).is_file():
            problems += check_page(name, (site / name).read_text(encoding="utf-8"))
    return problems


# Run in each page before its own scripts: record what the policy blocks.
LISTEN = """
window.__blocked = [];
document.addEventListener("securitypolicyviolation",
  e => window.__blocked.push(e.violatedDirective + " " + (e.blockedURI || "inline")));
"""
# Ask for every hosted face, then report which loaded.
FONTS_LOADED = """async () => {
  await Promise.allSettled(%s.map(f => document.fonts.load(f)));
  return [...document.fonts].filter(f => f.status === "loaded")
    .map(f => f.family.replaceAll('"', '') + " " + f.weight);
}"""
WANTED_FONTS = [f'{w.split()[0]} 16px "{family}"' for family, _, w in build_site.FONT_FACES]
DRAWN = {
    "viewer": "document.querySelectorAll('.srow').length >= 9 && $('drop').hidden",
    "sweep": "document.querySelectorAll('#chart polyline').length >= 9"
    " && $('answer').textContent !== ''",
    "index": f"document.querySelectorAll('li a').length === {len(build_site.PAGES)}",
}


CONTROLS = {
    "viewer": [
        "#next",
        "#next",
        "#prev",
        "#themeBtn",
        "#themeBtn",
        "#soundBtn",
        "#soundBtn",
        "#allBtn",
        "#mRace",
        "#play",
        "#play",
        "#mStep",
        "#sHdd",
        "#sSsd",
        "#howBtn",
        "#walkNext",
        "#walkNext",
        "#walkBack",
        "#howClose",
    ],
    "sweep": ["#mTime", "#sHdd", "#sSsd", "#mReads", "#themeBtn", "#themeBtn"],
}


def serve(site: Path) -> http.server.ThreadingHTTPServer:
    handler = functools.partial(QuietHandler, directory=str(site))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args: object) -> None:
        pass


def visit(page, url: str, kind: str, name: str) -> list[str]:
    problems = []
    page.goto(url, wait_until="networkidle")
    loaded = page.evaluate(FONTS_LOADED % WANTED_FONTS)
    for family, _, weight in build_site.FONT_FACES:
        if f"{family} {weight}" not in loaded:
            problems.append(f"{name}: font {family} {weight} not loaded")
    drawn = f"() => {{ const $ = id => document.getElementById(id); return {DRAWN[kind]}; }}"
    if not page.evaluate(drawn):
        problems.append(f"{name}: content not drawn")
    # Use the controls, so code that runs only on a click runs under the policy too.
    for selector in CONTROLS.get(kind, []):
        page.click(selector)
        page.wait_for_timeout(150)
    return problems + [f"{name}: blocked {b}" for b in page.evaluate("window.__blocked")]


def check_browser(site: Path) -> list[str]:
    from playwright.sync_api import sync_playwright

    server = serve(site)
    base = f"http://127.0.0.1:{server.server_address[1]}/"
    pages = [("", "index")] + [(f"{p.name}/", p.kind) for p in build_site.PAGES]
    problems: list[str] = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        for path, kind in pages:
            ctx = browser.new_context()
            page = ctx.new_page()
            page.add_init_script(LISTEN)
            errors: list[str] = []
            page.on("console", lambda m, e=errors: e.append(m.text) if m.type == "error" else None)
            page.on("pageerror", lambda x, e=errors: e.append(str(x)))

            def outside(route, e=errors):
                e.append(f"request left the site: {route.request.url}")
                route.abort()

            page.route(re.compile(r"^(?!" + re.escape(base) + ")"), outside)
            name = path or "index.html"
            try:
                problems += visit(page, base + path, kind, name)
            except Exception as e:  # report it with the rest, don't stop at one page
                problems.append(f"{name}: {type(e).__name__}: {e}")
            problems += [f"{name}: {e}" for e in errors]
            ctx.close()
        browser.close()
    server.shutdown()
    return problems


def main() -> int:
    site = build_site.OUT
    if not site.is_dir():
        print(f"no site at {site}: run site/build_site.py first")
        return 1
    problems = check_static(site)
    if not problems:
        problems = check_browser(site)
    for p in problems:
        print(p)
    print("site OK" if not problems else f"{len(problems)} problem(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
