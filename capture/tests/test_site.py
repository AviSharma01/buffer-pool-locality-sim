"""site/build_site.py hardens pages for the web, and site/check_site.py's
static checks catch a page that isn't. (The browser checks run in
site/check_site.py itself, on the built site.)
"""

from __future__ import annotations

import base64
import hashlib
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "site"))
import build_site  # noqa: E402
import check_site  # noqa: E402

HEAD = '<html><head>\n<meta charset="utf-8">\n' + build_site.GOOGLE_FONTS
PAGE = (
    HEAD + "<style>body{color:red}</style>\n</head><body>\n"
    '<script id="run" type="application/json">{"a": 1}</script>\n'
    "<script>console.log(1)</script>\n</body></html>\n"
)


def sha(text: str) -> str:
    return "'sha256-" + base64.b64encode(hashlib.sha256(text.encode()).digest()).decode() + "'"


def test_fonts_are_hosted_not_fetched() -> None:
    out = build_site.harden(PAGE, "../")
    assert "fonts.googleapis" not in out and "fonts.gstatic" not in out
    for family, file, _ in build_site.FONT_FACES:
        assert f'font-family:"{family}"' in out
        assert f"url(../fonts/{file})" in out
        assert (build_site.FONTS / file).is_file()
    for file in build_site.FONT_LICENCES:
        assert "Open Font License" in (build_site.FONTS / file).read_text()


def test_the_policy_allows_exactly_the_pages_own_code() -> None:
    out = build_site.harden(PAGE, "../")
    policy = check_site.META.search(out)["policy"]
    style = build_site.STYLE.search(out)["body"]  # with the font rules added
    assert f"script-src {sha('console.log(1)')};" in policy
    assert f"style-src {sha(style)};" in policy
    assert sha('{"a": 1}') not in policy, "data blocks don't run, so they get no hash"
    assert "unsafe-inline" not in policy and "unsafe-eval" not in policy
    for part in ["default-src 'none'", "font-src 'self'", "base-uri 'none'", "form-action 'none'"]:
        assert part in policy
    assert out.index("Content-Security-Policy") < out.index("<style>") < out.index("<script")


@pytest.mark.parametrize(
    "page, error",
    [
        (PAGE.replace(build_site.GOOGLE_FONTS, ""), "head changed"),
        (
            PAGE.replace(
                "<script>console", '<script src="https://x.example/a.js"></script><script>console'
            ),
            "outside",
        ),
        (
            PAGE.replace(
                "</head>", '<link rel="stylesheet" href="https://x.example/a.css"></head>'
            ),
            "outside",
        ),
    ],
)
def test_harden_refuses_pages_it_cant_lock_down(page: str, error: str) -> None:
    with pytest.raises(ValueError, match=error):
        build_site.harden(page, "../")


def test_the_real_templates_harden_and_pass_the_static_check() -> None:
    for template in ["index.html", "sweep.html"]:
        page = build_site.harden((REPO / "viewer" / template).read_text(), "../")
        assert check_site.check_page(template, page) == []
    assert check_site.check_page("index.html", build_site.harden_index(build_site.index())) == []


def test_the_static_check_catches_a_page_that_isnt_locked_down() -> None:
    good = build_site.harden(PAGE, "../")
    assert check_site.check_page("p", good) == []
    changed = good.replace("console.log(1)", "console.log(2)")
    assert "hashes don't match" in check_site.check_page("p", changed)[0]
    assert "0 Content-Security-Policy" in check_site.check_page("p", PAGE)[0]
    late = check_site.META.sub("", good).replace(
        "</body>", check_site.META.search(good)[0] + "</body>"
    )
    assert "comes after" in check_site.check_page("p", late)[0]
    outside = good.replace("<body>", '<body><a href="https://elsewhere.example/">x</a>')
    assert "outside address https://elsewhere.example/" in check_site.check_page("p", outside)[0]


def test_the_file_check_wants_exactly_the_site(tmp_path: Path) -> None:
    for name in check_site.expected():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("x")
    assert check_site.check_files(tmp_path) == []
    (tmp_path / "secret.txt").write_text("x")
    (tmp_path / "fonts" / "geist-400.woff2").unlink()
    (tmp_path / "shop" / "index.html").write_text("x" * (check_site.PAGE_LIMIT + 1))
    problems = check_site.check_files(tmp_path)
    assert "unexpected file: secret.txt" in problems
    assert "missing file: fonts/geist-400.woff2" in problems
    assert any(p.startswith("shop/index.html:") and "over" in p for p in problems)
