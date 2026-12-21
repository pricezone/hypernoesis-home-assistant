"""Tests for cutting text into sentences and joining MP3 pieces."""

from collections.abc import AsyncIterator

import pytest

from custom_components.hypernoesis.mp3 import Mp3Joiner, strip_header
from custom_components.hypernoesis.sentences import SentenceSplitter
from custom_components.hypernoesis.text import truncate_utf16, utf16_len


def _split(*chunks: str) -> list[str]:
    splitter = SentenceSplitter()
    sentences = [sentence for chunk in chunks for sentence in splitter.add(chunk)]
    return [*sentences, *splitter.finish()]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Γεια σου. Τι κάνεις; Καλά!", ["Γεια σου.", "Τι κάνεις;", "Καλά!"]),
        ("It is 21.5 degrees. Done.", ["It is 21.5 degrees.", "Done."]),
        ("Ο κ. Παπαδόπουλος ήρθε. Ναι.", ["Ο κ. Παπαδόπουλος ήρθε.", "Ναι."]),
        ("Φέρε π.χ. ψωμί. Εντάξει.", ["Φέρε π.χ. ψωμί.", "Εντάξει."]),
        ("Call Dr. Smith now. Ok.", ["Call Dr. Smith now.", "Ok."]),
        ("Wait... what?! Yes.", ["Wait...", "what?!", "Yes."]),
        ('He said "go." Then left.', ['He said "go."', "Then left."]),
        ("First line\nSecond line", ["First line", "Second line"]),
        ("1. Lights on\n2. Music", ["1. Lights on", "2. Music"]),
        ("   ", []),
        ("No end", ["No end"]),
    ],
)
def test_sentences(text: str, expected: list[str]) -> None:
    """Sentences are cut where they end and nowhere else."""
    assert _split(text) == expected
    # Streamed one character at a time, the result is the same.
    assert _split(*text) == expected


def test_first_sentence_comes_out_early() -> None:
    """A sentence comes out as soon as the next word starts."""
    splitter = SentenceSplitter()
    assert splitter.add("Ναι, το άναψα.") == []
    assert splitter.add(" Θέλεις") == ["Ναι, το άναψα."]
    assert splitter.add(" κάτι άλλο;") == []
    assert splitter.finish() == ["Θέλεις κάτι άλλο;"]


def test_long_text_without_end() -> None:
    """Text without a sentence end is cut at a space within the limit."""
    splitter = SentenceSplitter(max_chars=20)
    pieces = splitter.add("word " * 10) + splitter.finish()
    assert all(0 < len(piece) <= 20 for piece in pieces)
    assert " ".join(pieces).split() == ["word"] * 10


def test_long_sentence_at_once() -> None:
    """A sentence longer than the limit is cut, also when it arrives at once."""
    splitter = SentenceSplitter(max_chars=20)
    pieces = splitter.add("word " * 10 + "end. Next") + splitter.finish()
    assert all(0 < utf16_len(piece) <= 20 for piece in pieces)
    assert " ".join(pieces).split() == [*["word"] * 10, "end.", "Next"]


def test_limit_counts_utf16() -> None:
    """The limit counts UTF-16 code units, as the server does: an emoji is two."""
    splitter = SentenceSplitter(max_chars=10)
    pieces = splitter.add("😀" * 12) + splitter.finish()
    assert pieces == ["😀" * 5, "😀" * 5, "😀" * 2]


@pytest.mark.parametrize(
    ("text", "limit", "expected"),
    [("abc", 5, "abc"), ("abcdef", 3, "abc"), ("a😀b", 2, "a"), ("😀😀", 3, "😀")],
)
def test_truncate_utf16(text: str, limit: int, expected: str) -> None:
    """Text is cut by UTF-16 code units and never inside a character."""
    assert truncate_utf16(text, limit) == expected
    assert utf16_len(truncate_utf16(text, limit)) <= limit


def _id3(size: int = 20) -> bytes:
    body = b"\x00" * size
    synchsafe = bytes(((size >> shift) & 0x7F) for shift in (21, 14, 7, 0))
    return b"ID3\x04\x00\x00" + synchsafe + body


# MPEG 1 layer III, 128 kbit/s, 44.1 kHz, mono: frames of 417 bytes.
FRAME_HEADER = bytes([0xFF, 0xFB, 0x90, 0xC4])
FRAME_LENGTH = 417


def _frame(fill: int) -> bytes:
    return FRAME_HEADER + bytes([fill]) * (FRAME_LENGTH - 4)


def _info_frame() -> bytes:
    frame = bytearray(_frame(0))
    frame[4 + 17 : 4 + 21] = b"Info"
    return bytes(frame)


def test_strip_header() -> None:
    """ID3 tags and Info frames are found and dropped."""
    piece = _id3() + _info_frame() + _frame(1)
    assert strip_header(piece, keep_id3=False) == _frame(1)
    assert strip_header(piece, keep_id3=True) == _id3() + _frame(1)
    assert strip_header(_frame(1) + _frame(2), keep_id3=False) == _frame(1) + _frame(2)
    # More bytes are needed before deciding.
    assert strip_header(piece[:12], keep_id3=False) is None
    assert strip_header(b"ID", keep_id3=False) is None


async def _chunked(data: bytes, size: int) -> AsyncIterator[bytes]:
    for start in range(0, len(data), size):
        yield data[start : start + size]


async def test_joined_pieces_are_one_stream() -> None:
    """Only the first piece keeps its ID3 tag and no Info frame is left."""
    joiner = Mp3Joiner()
    out = b""
    for fill in (1, 2, 3):
        piece = _id3() + _info_frame() + _frame(fill) + _frame(fill)
        async for chunk in joiner.piece(_chunked(piece, 7)):
            out += chunk
    assert out == _id3() + b"".join(_frame(fill) * 2 for fill in (1, 2, 3))
    assert out.count(b"ID3") == 1
    assert b"Info" not in out
