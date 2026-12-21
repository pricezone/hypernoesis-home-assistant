"""Text lengths as the HyperNoesis server counts them.

The server counts UTF-16 code units, like JavaScript: an emoji counts twice.
"""


def utf16_len(text: str) -> int:
    """Return the length of a text in UTF-16 code units."""
    return len(text.encode("utf-16-le")) // 2


def truncate_utf16(text: str, limit: int) -> str:
    """Cut a text to at most limit UTF-16 code units, never inside a character."""
    if len(text) * 2 <= limit:
        return text
    # A character cut in half at the end is dropped by errors="ignore".
    return text.encode("utf-16-le")[: limit * 2].decode("utf-16-le", errors="ignore")
