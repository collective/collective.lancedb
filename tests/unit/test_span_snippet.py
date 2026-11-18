from __future__ import annotations

from collective.lancedb.backend.records import DocumentText
from collective.lancedb.snippet.markup import highlight_html
from collective.lancedb.vector.snippet import span_snippet

GEN = "0000000000000001"


def text_of(body: str) -> DocumentText:
    return DocumentText("u1", GEN, "The title", "About it", body)


def test_span_is_cut_and_escaped() -> None:
    body = "First part. The <b>chunk</b> that was nearest & more. Last part."
    start = body.index("The <b>")
    end = body.index(" Last")
    snippet = span_snippet(text_of(body), start, end, max_chars=160)
    assert snippet is not None
    # The chunk itself, with marks where the body goes on.
    assert snippet.text == "\u2026The <b>chunk</b> that was nearest & more.\u2026"
    assert snippet.source == "body"
    assert snippet.highlights == ()
    # Plain text here; the one place that escapes makes it safe.
    assert highlight_html(snippet.text, snippet.highlights) == (
        "\u2026The &lt;b&gt;chunk&lt;/b&gt; that was nearest &amp; more.\u2026"
    )


def test_span_at_the_ends_of_the_body_has_no_marks() -> None:
    body = "one two three four"
    whole = span_snippet(text_of(body), 0, len(body), max_chars=160)
    assert whole is not None and whole.text == body
    head = span_snippet(text_of(body), 0, 7, max_chars=160)
    assert head is not None and head.text == "one two\u2026"
    tail = span_snippet(text_of(body), 8, len(body), max_chars=160)
    assert tail is not None and tail.text == "\u2026three four"


def test_long_span_is_cut_at_max_chars() -> None:
    body = "x" * 50 + "y" * 500 + "z" * 50
    snippet = span_snippet(text_of(body), 50, 550, max_chars=160)
    assert snippet is not None
    assert snippet.text == "\u2026" + "y" * 160 + "\u2026"
    # Cut inside the chunk: the mark says there is more, also at the end
    # of the body.
    last = span_snippet(text_of("y" * 500), 0, 500, max_chars=160)
    assert last is not None and last.text == "y" * 160 + "\u2026"


def test_span_shows_no_text_of_the_title_or_description() -> None:
    snippet = span_snippet(text_of("the body text"), 4, 8, max_chars=160)
    assert snippet is not None
    assert snippet.text == "\u2026body\u2026"
    assert "title" not in snippet.text and "About" not in snippet.text


def test_span_beyond_body_is_unavailable() -> None:
    # The body changed after it was embedded: the position is not in it.
    text = text_of("a short body")
    assert span_snippet(text, 5, 13, max_chars=160) is None
    assert span_snippet(text, 12, 20, max_chars=160) is None
    assert span_snippet(text, 100, 200, max_chars=160) is None
    assert span_snippet(text_of(""), 0, 5, max_chars=160) is None


def test_span_beyond_body_limit_is_unavailable() -> None:
    # The service reads the body up to a limit; a chunk behind it cannot be
    # shown, and one that only starts before it is not shown in part.
    limit = 200
    body = ("word " * 100)[:limit]
    text = text_of(body)
    assert span_snippet(text, 150, 200, max_chars=160) is not None
    assert span_snippet(text, 150, 201, max_chars=160) is None
    assert span_snippet(text, 400, 450, max_chars=160) is None


def test_odd_positions_are_unavailable() -> None:
    text = text_of("a short body")
    for start, end in ((-1, 5), (5, 5), (7, 3)):
        assert span_snippet(text, start, end, max_chars=160) is None
    assert span_snippet(text, 0, 5, max_chars=0) is None
