from __future__ import annotations

import re

import pytest

from collective.lancedb.vector.chunker import CHUNKER_VERSION
from collective.lancedb.vector.chunker import MAX_CHUNKS_PER_DOCUMENT
from collective.lancedb.vector.chunker import MIN_CUT_RATIO
from collective.lancedb.vector.chunker import Chunk
from collective.lancedb.vector.chunker import ChunkBudgetExceeded
from collective.lancedb.vector.chunker import sentence_ends
from collective.lancedb.vector.chunker import split

# Japanese punctuation and text, written as escapes (the repository is ASCII).
MARU = "\u3002"  # ideographic full stop
OPEN_KAGI = "\u300c"
CLOSE_KAGI = "\u300d"
HIRAGANA_A = "\u3042"
KANJI = "\u691c\u7d22"  # two ideographs

_TOKEN_RE = re.compile(r"[A-Za-z0-9]{1,4}|[^\sA-Za-z0-9]")


class FakeBoundaries:
    """A stand-in tokenizer.

    A run of ASCII letters and digits is cut into tokens of up to four
    characters; every other character that is not white space is one token.
    """

    def __init__(self, max_tokens: int = 10, *, prefix_tokens: int = 0) -> None:
        self.max_tokens = max_tokens
        self.prefix_tokens = prefix_tokens

    def passage_budget(self) -> int:
        return self.max_tokens - self.prefix_tokens

    def offsets(self, text: str) -> list[tuple[int, int]]:
        return [match.span() for match in _TOKEN_RE.finditer(text)]

    def count(self, text: str) -> int:
        return len(self.offsets(text))


class ContextBoundaries(FakeBoundaries):
    """A cut-out string counts ``extra`` tokens more than its window did.

    Subword tokenizers look at neighbouring characters, so a slice can
    tokenize into more tokens than the same characters inside the document.
    """

    def __init__(self, max_tokens: int = 10, *, extra: int = 2) -> None:
        super().__init__(max_tokens)
        self.extra = extra

    def count(self, text: str) -> int:
        return super().count(text) + self.extra


class HeavyCharacterBoundaries(FakeBoundaries):
    """Every character alone already counts three tokens."""

    def count(self, text: str) -> int:
        return 3 * len(text.replace(" ", ""))


class SymbolRunBoundaries(FakeBoundaries):
    """Offsets see each symbol; a cut-out run of symbols counts as one."""

    def count(self, text: str) -> int:
        return len(re.findall(r"[A-Za-z0-9]{1,4}|[^\sA-Za-z0-9]+", text))


class WholeWordBoundaries(FakeBoundaries):
    """Locates whole words, but counts a word as its four-character pieces."""

    def offsets(self, text: str) -> list[tuple[int, int]]:
        return [match.span() for match in re.finditer(r"\S+", text)]

    def count(self, text: str) -> int:
        return len(_TOKEN_RE.findall(text))


class OverlappingBoundaries(FakeBoundaries):
    """Reports each two-character token twice, as two overlapping spans."""

    def offsets(self, text: str) -> list[tuple[int, int]]:
        spans = []
        for match in re.finditer(r"[a-z]{2}", text):
            spans.append((match.start(), match.end()))
            spans.append((match.start(), match.end()))
        return spans


def texts(text: str, chunks: list[Chunk]) -> list[str]:
    return [text[chunk.source_start : chunk.source_end] for chunk in chunks]


def words(count: int) -> str:
    return " ".join(f"w{number:03d}" for number in range(count))


SAMPLES = [
    "aa bb cc dd ee ff gg hh. ii jj kk ll mm.",
    "aa bb. cc dd ee ff gg hh ii jj kk ll",
    words(57),
    HIRAGANA_A * 57,
    f"{KANJI * 4}{MARU}Plone 6.2 is out. {KANJI * 7}{MARU}{HIRAGANA_A * 9}",
    "  leading and trailing white space \n\n and a break.  ",
    "one. two! three? four. five! six? seven. eight! nine? ten. eleven!",
    "!!! ??? ... *** --- ((( )))",
    "x" * 90,
]


def test_version_names_the_method() -> None:
    assert CHUNKER_VERSION == "sentence-1"
    assert MIN_CUT_RATIO == 0.7
    assert MAX_CHUNKS_PER_DOCUMENT == 256


@pytest.mark.parametrize("text", ["", " ", " \n\t ", "\u3000\u3000"])
def test_empty_text_gives_no_chunks(text: str) -> None:
    assert split(text, FakeBoundaries()) == ([], False)


def test_cuts_after_sentence_end() -> None:
    text = "aa bb cc dd ee ff gg hh. ii jj kk ll mm."
    chunks, truncated = split(text, FakeBoundaries(10))
    assert texts(text, chunks) == ["aa bb cc dd ee ff gg hh.", "ii jj kk ll mm."]
    assert [chunk.token_count for chunk in chunks] == [9, 6]
    assert [chunk.index for chunk in chunks] == [0, 1]
    assert not truncated


def test_cut_takes_closing_quotes_and_brackets() -> None:
    text = 'x "aa bb cc dd ee ff gg." hh ii jj kk ll'
    chunks, _ = split(text, FakeBoundaries(12))
    assert texts(text, chunks) == ['x "aa bb cc dd ee ff gg."', "hh ii jj kk ll"]

    japanese = f"{OPEN_KAGI}{HIRAGANA_A * 7}{MARU}{CLOSE_KAGI}{HIRAGANA_A * 5}"
    chunks, _ = split(japanese, FakeBoundaries(10))
    assert texts(japanese, chunks) == [
        f"{OPEN_KAGI}{HIRAGANA_A * 7}{MARU}{CLOSE_KAGI}",
        HIRAGANA_A * 5,
    ]


def test_no_cut_before_min_ratio() -> None:
    # The only sentence end is after 3 of 10 tokens: too early to cut.
    text = "aa bb. cc dd ee ff gg hh ii jj kk ll"
    chunks, _ = split(text, FakeBoundaries(10))
    assert texts(text, chunks) == ["aa bb. cc dd ee ff gg hh ii", "jj kk ll"]

    # After 6 of 10 tokens is still before 70%.
    text = "aa bb cc dd ee. ff gg hh ii jj kk"
    chunks, _ = split(text, FakeBoundaries(10))
    assert texts(text, chunks) == ["aa bb cc dd ee. ff gg hh ii", "jj kk"]

    # After 7 of 10 tokens is at 70%: cut there.
    text = "aa bb cc dd ee ff. gg hh ii jj kk"
    chunks, _ = split(text, FakeBoundaries(10))
    assert texts(text, chunks) == ["aa bb cc dd ee ff.", "gg hh ii jj kk"]


def test_last_sentence_end_within_budget_wins() -> None:
    text = "aa bb cc dd ee ff. gg. hh ii jj kk"
    chunks, _ = split(text, FakeBoundaries(10))
    assert texts(text, chunks) == ["aa bb cc dd ee ff. gg.", "hh ii jj kk"]


def test_period_between_digits_is_not_a_boundary() -> None:
    assert sentence_ends("v 3.14 is out. ok") == [14]
    assert sentence_ends("1.2.3") == []
    assert sentence_ends("it is 3. Then") == [8]
    # The period sits after 8 of 10 tokens, where a sentence end would be cut.
    text = "aa bb cc dd ee ff 3.14 gg hh ii jj kk"
    chunks, _ = split(text, FakeBoundaries(10))
    assert texts(text, chunks) == ["aa bb cc dd ee ff 3.14 gg", "hh ii jj kk"]


def test_sentence_ends_know_both_scripts() -> None:
    assert sentence_ends("a. b! c? d") == [2, 5, 8]
    assert sentence_ends(f"{HIRAGANA_A}{MARU}{HIRAGANA_A}\uff01\uff1f") == [2, 5]
    assert sentence_ends('He said "no." Then') == [13]
    assert sentence_ends("wait... what?!") == [7, 14]
    assert sentence_ends("no end here\nnor here") == []


def test_long_sentence_falls_back_to_token_window() -> None:
    text = words(25)
    chunks, truncated = split(text, FakeBoundaries(10))
    assert [chunk.token_count for chunk in chunks] == [10, 10, 5]
    assert texts(text, chunks) == [words(25)[:49], words(25)[50:99], words(25)[100:]]
    assert not truncated

    unbroken = HIRAGANA_A * 25
    chunks, _ = split(unbroken, FakeBoundaries(10))
    assert [(c.source_start, c.source_end) for c in chunks] == [
        (0, 10),
        (10, 20),
        (20, 25),
    ]


def test_cut_out_text_is_counted_again_and_fitted() -> None:
    # Every slice counts 2 more than its window: 8 window tokens fit, not 10.
    text = words(25)
    boundaries = ContextBoundaries(10, extra=2)
    chunks, _ = split(text, boundaries)
    assert [chunk.token_count for chunk in chunks] == [10, 10, 10, 3]
    assert all(boundaries.count(part) <= 10 for part in texts(text, chunks))
    assert " ".join(texts(text, chunks)) == text


def test_fitting_shortens_by_the_excess_not_token_by_token() -> None:
    # Tokenizing is the expensive part: a chunk that is 8 tokens over is
    # shortened by 8 at once, not counted again 8 times.
    calls = []

    class Counting(ContextBoundaries):
        def count(self, text: str) -> int:
            calls.append(text)
            return super().count(text)

    chunks, _ = split(words(40), Counting(20, extra=8))
    assert [chunk.token_count for chunk in chunks] == [20, 20, 20, 12]
    assert len(calls) <= 3 * len(chunks)


def test_token_longer_than_budget_is_cut_by_characters() -> None:
    # One located token of 12 characters counts 3; the budget is 2.
    text = "abcdefghijkl mn"
    chunks, _ = split(text, WholeWordBoundaries(2))
    assert texts(text, chunks) == ["abcdefgh", "ijkl mn"]
    assert [chunk.token_count for chunk in chunks] == [2, 2]


@pytest.mark.parametrize("text", SAMPLES)
@pytest.mark.parametrize("budget", [1, 2, 3, 7, 10, 64])
def test_chunks_cover_text_without_overlap(text: str, budget: int) -> None:
    chunks, truncated = split(text, FakeBoundaries(budget))
    assert not truncated
    assert [chunk.index for chunk in chunks] == list(range(len(chunks)))
    position = 0
    for chunk in chunks:
        # Nothing but white space lies between two chunks, and no character
        # is in two of them.
        assert chunk.source_start >= position
        assert text[position : chunk.source_start].strip() == ""
        assert chunk.source_start < chunk.source_end
        part = text[chunk.source_start : chunk.source_end]
        assert part == part.strip()
        position = chunk.source_end
    assert text[position:].strip() == ""


def test_overlapping_token_spans_do_not_overlap_chunks() -> None:
    text = "ab cd ef gh ij kl"
    chunks, _ = split(text, OverlappingBoundaries(4))
    spans = [(chunk.source_start, chunk.source_end) for chunk in chunks]
    assert spans == [(0, 5), (6, 11), (12, 17)]


def test_every_chunk_within_budget() -> None:
    for text in SAMPLES:
        for budget in (1, 2, 3, 7, 10, 64):
            for extra in (0, 1, 3):
                boundaries = ContextBoundaries(budget + extra, extra=extra)
                chunks, _ = split(text, boundaries)
                for chunk in chunks:
                    part = text[chunk.source_start : chunk.source_end]
                    assert chunk.token_count == boundaries.count(part)
                    assert chunk.token_count <= boundaries.passage_budget()

    # No cut can bring a chunk under the budget here, so the document is
    # refused instead of being embedded with its end silently dropped.
    with pytest.raises(ChunkBudgetExceeded):
        split("ab cd", HeavyCharacterBoundaries(2))


def test_budget_counts_prefix() -> None:
    text = words(24)
    chunks, _ = split(text, FakeBoundaries(10, prefix_tokens=2))
    assert [chunk.token_count for chunk in chunks] == [8, 8, 8]


def test_budget_must_leave_room_for_text() -> None:
    with pytest.raises(ValueError):
        split("text", FakeBoundaries(2, prefix_tokens=2))


def test_japanese_and_english_mixed() -> None:
    first = f"{KANJI * 4}{MARU}"  # 9 tokens
    second = "Plone 6.2 is out."  # Plon e 6 . 2 is out . = 8 tokens
    third = f"{KANJI * 3}{MARU}"  # 7 tokens
    text = f"{first}{second} {third}"
    chunks, truncated = split(text, FakeBoundaries(10))
    assert texts(text, chunks) == [first, second, third]
    assert [chunk.token_count for chunk in chunks] == [9, 8, 7]
    assert not truncated

    chunks, _ = split(text, FakeBoundaries(20))
    assert texts(text, chunks) == [f"{first}{second}", third]


def test_symbol_only_tail_joins_the_previous_chunk() -> None:
    text = "aa bb cc dd ee ff gg hh. ***"
    chunks, _ = split(text, SymbolRunBoundaries(10))
    assert texts(text, chunks) == [text]
    assert chunks[0].token_count == 10


def test_symbol_only_tail_stays_alone_when_it_does_not_fit() -> None:
    text = "aa bb cc dd ee ff gg hh. ***"
    chunks, _ = split(text, FakeBoundaries(10))
    assert texts(text, chunks) == ["aa bb cc dd ee ff gg hh.", "***"]


def test_text_without_tokens_gives_no_chunks() -> None:
    class NoTokens(FakeBoundaries):
        def offsets(self, text: str) -> list[tuple[int, int]]:
            return []

    assert split("\x00\x01", NoTokens()) == ([], False)


def test_document_chunk_limit_is_reported() -> None:
    boundaries = FakeBoundaries(2)
    exact = words(2 * MAX_CHUNKS_PER_DOCUMENT)
    chunks, truncated = split(exact, boundaries)
    assert len(chunks) == MAX_CHUNKS_PER_DOCUMENT
    assert not truncated

    chunks, truncated = split(exact + "  \n", boundaries)
    assert len(chunks) == MAX_CHUNKS_PER_DOCUMENT
    assert not truncated

    over = words(2 * MAX_CHUNKS_PER_DOCUMENT + 1)
    chunks, truncated = split(over, boundaries)
    assert len(chunks) == MAX_CHUNKS_PER_DOCUMENT
    assert truncated
    # The cut is at the end: the first 256 chunks are those of the full text.
    assert chunks[-1].source_end == len(exact)
