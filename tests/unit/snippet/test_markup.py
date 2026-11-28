"""HTML from a snippet: escape first, then <mark>."""

from __future__ import annotations

import random
import re

from collective.lancedb.snippet.markup import highlight_html


def test_escape_before_mark() -> None:
    text = '<script>alert("x")</script> & <b>'
    start = text.index("script")
    html = highlight_html(text, [(start, start + 6), (len(text) - 3, len(text))])
    assert html == (
        "&lt;<mark>script</mark>&gt;alert(&quot;x&quot;)&lt;/script&gt; &amp; "
        "<mark>&lt;b&gt;</mark>"
    )
    assert "<script" not in html


def test_no_ranges_is_escaped_text() -> None:
    assert highlight_html("a < b", []) == "a &lt; b"


def test_overlapping_ranges_are_merged() -> None:
    assert highlight_html("abcdef", [(0, 2), (1, 3)]) == "<mark>abc</mark>def"
    # Adjacent ranges are merged too; the order of the ranges does not matter.
    assert highlight_html("abcdef", [(3, 4), (1, 3)]) == "a<mark>bcd</mark>ef"
    assert highlight_html("abcdef", [(0, 5), (1, 2)]) == "<mark>abcde</mark>f"


def test_out_of_range_is_clamped() -> None:
    assert highlight_html("abc", [(-5, 1), (2, 99)]) == (
        "<mark>a</mark>b<mark>c</mark>"
    )
    assert highlight_html("abc", [(2, 2), (3, 1), (10, 12)]) == "abc"
    # A negative start would slice from the end of the text.
    assert highlight_html("abc", [(-1, 2)]) == "<mark>ab</mark>c"


def test_empty_text() -> None:
    assert highlight_html("", []) == ""
    assert highlight_html("", [(0, 3)]) == ""


TAG = re.compile(r"<[^>]*>")


def test_only_mark_tags_are_produced() -> None:
    rng = random.Random(11)
    alphabet = ["<", ">", "&", '"', "'", "a", "<mark>", "</mark>", "<script>", " "]
    for _ in range(1000):
        text = "".join(rng.choices(alphabet, k=rng.randint(0, 30)))
        ranges = [
            (rng.randint(-3, len(text) + 3), rng.randint(-3, len(text) + 3))
            for _ in range(rng.randint(0, 5))
        ]
        html = highlight_html(text, ranges)
        tags = TAG.findall(html)
        assert set(tags) <= {"<mark>", "</mark>"}, (text, ranges, html)
        assert html.count("<mark>") == html.count("</mark>")
        assert "<mark><mark>" not in html
        unmarked = html.replace("<mark>", "").replace("</mark>", "")
        assert "<" not in unmarked and ">" not in unmarked
