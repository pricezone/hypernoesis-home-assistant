"""Cut streamed text into sentences for text to speech."""

import re
from typing import Final

from .text import truncate_utf16, utf16_len

# Greek ends a question with ";", the Greek question mark is "\u037e".
TERMINATORS: Final = frozenset(".!?;\u037e…")
CLOSERS: Final = frozenset("\"')]}»”’")
# Words that end with a dot without ending the sentence, in lower case.
ABBREVIATIONS: Final = frozenset(
    {
        "κ.",
        "κα.",
        "δηλ.",
        "βλ.",
        "τηλ.",
        "οδ.",
        "αρ.",
        "αγ.",
        "σελ.",
        "dr.",
        "mr.",
        "mrs.",
        "ms.",
        "prof.",
        "st.",
        "vs.",
        "no.",
        "approx.",
    }
)
# "π.χ.", "e.g.", "U.S.", single initials such as "J." and numbers such as "1.".
DOTTED_WORD: Final = re.compile(r"(?:\w\.)+|\d+\.")
# In UTF-16 code units, as the server counts them.
MAX_PIECE_CHARS: Final = 5_000


class SentenceSplitter:
    """Collect text as it streams in and return each sentence once it ends."""

    def __init__(self, max_chars: int = MAX_PIECE_CHARS) -> None:
        """Initialize the splitter."""
        self._buffer = ""
        self._max_chars = max_chars

    def add(self, text: str) -> list[str]:
        """Add text and return the sentences it completed."""
        self._buffer += text
        sentences: list[str] = []
        while (end := self._sentence_end()) is not None:
            sentence, self._buffer = self._buffer[:end], self._buffer[end:]
            if sentence := sentence.strip():
                sentences.append(sentence)
        return sentences

    def finish(self) -> list[str]:
        """Return what is left once the text is complete."""
        rest, self._buffer = self._buffer.strip(), ""
        pieces: list[str] = []
        while utf16_len(rest) > self._max_chars:
            cut = _cut_long(rest, self._max_chars)
            pieces.append(rest[:cut].strip())
            rest = rest[cut:].strip()
        if rest:
            pieces.append(rest)
        return pieces

    def _sentence_end(self) -> int | None:
        """Return where the first complete sentence in the buffer ends.

        A sentence longer than the limit is cut before the limit.
        """
        text = self._buffer
        end = _find_end(text)
        if utf16_len(text if end is None else text[:end]) > self._max_chars:
            return _cut_long(text, self._max_chars)
        return end


def _find_end(text: str) -> int | None:
    """Return where the first complete sentence of a text ends."""
    index = 0
    while index < len(text):
        char = text[index]
        if char == "\n":
            return index + 1
        if char in TERMINATORS:
            end = index
            while end < len(text) and text[end] in TERMINATORS:
                end += 1
            while end < len(text) and text[end] in CLOSERS:
                end += 1
            if end == len(text):
                # The next character decides, as in "3.5" or "π.χ.".
                break
            if text[end].isspace() and not _is_abbreviation(text, index, end):
                return end
            index = end
            continue
        index += 1
    return None


def _is_abbreviation(text: str, index: int, end: int) -> bool:
    """Return if a single dot at index ends a word that is not a sentence end."""
    if text[index:end].rstrip("".join(CLOSERS)) != ".":
        return False
    start = index
    while start > 0 and not text[start - 1].isspace():
        start -= 1
    word = text[start : index + 1].lstrip("".join(CLOSERS) + "(")
    return word.lower() in ABBREVIATIONS or bool(DOTTED_WORD.fullmatch(word))


def _cut_long(text: str, max_chars: int) -> int:
    """Return where to cut a text that has no sentence end in time."""
    limit = max(len(truncate_utf16(text, max_chars)), 1)
    cut = text.rfind(" ", 0, limit)
    return cut if cut > 0 else limit
