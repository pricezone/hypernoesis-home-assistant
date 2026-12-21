"""Join MP3 pieces into one stream.

Every piece the server sends starts with an ID3 tag, and an encoder may put
an Xing or Info frame first that gives the length of that piece only. Inside
one stream both can make a player stop or stutter, so they are dropped from
the start of every piece but the first, which keeps its ID3 tag.
"""

from collections.abc import AsyncGenerator, AsyncIterable
from typing import Final

ID3_HEADER_BYTES: Final = 10
FRAME_HEADER_BYTES: Final = 4
# Enough of a frame to find an Xing, Info or VBRI tag in it.
FRAME_PROBE_BYTES: Final = 4 + 32 + 4
BITRATES_V1: Final = (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320)
BITRATES_V2: Final = (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160)
SAMPLE_RATES_V1: Final = (44100, 48000, 32000)


class Mp3Joiner:
    """Clean the start of each MP3 piece so the pieces play as one stream."""

    def __init__(self) -> None:
        """Initialize the joiner."""
        self._first = True

    async def piece(self, chunks: AsyncIterable[bytes]) -> AsyncGenerator[bytes]:
        """Yield one piece without the headers that do not belong mid-stream."""
        keep_id3, self._first = self._first, False
        head = b""
        cleaned = False
        async for chunk in chunks:
            if cleaned:
                yield chunk
                continue
            head += chunk
            if (result := strip_header(head, keep_id3=keep_id3)) is not None:
                cleaned = True
                if result:
                    yield result
        if not cleaned and (
            rest := strip_header(head, keep_id3=keep_id3, complete=True)
        ):
            yield rest


def strip_header(
    data: bytes, *, keep_id3: bool, complete: bool = False
) -> bytes | None:
    """Return the start of a piece without its ID3 tag and Xing or Info frame.

    Returns None while more bytes are needed to decide, unless the piece is
    complete.
    """
    tag_end = 0
    if data[:3] == b"ID3":
        if len(data) < ID3_HEADER_BYTES:
            return data if complete else None
        size = 0
        for byte in data[6:10]:
            size = (size << 7) | (byte & 0x7F)
        footer = ID3_HEADER_BYTES if data[5] & 0x10 else 0
        tag_end = ID3_HEADER_BYTES + size + footer
    elif len(data) < 3 and b"ID3".startswith(data) and not complete:
        return None

    head = data[:tag_end] if keep_id3 else b""
    if len(data) < tag_end + FRAME_PROBE_BYTES and not complete:
        return None
    frame = data[tag_end:]
    if (frame_length := _info_frame_length(frame)) is not None:
        if len(frame) < frame_length and not complete:
            return None
        frame = frame[frame_length:]
    return head + frame


def _info_frame_length(frame: bytes) -> int | None:
    """Return the length of an Xing, Info or VBRI frame at the start, if any."""
    if len(frame) < FRAME_PROBE_BYTES or frame[0] != 0xFF or frame[1] & 0xE0 != 0xE0:
        return None
    version = (frame[1] >> 3) & 0x03  # 3 is MPEG 1, 2 is MPEG 2, 0 is MPEG 2.5
    layer = (frame[1] >> 1) & 0x03  # 1 is layer III
    bitrate_index = frame[2] >> 4
    rate_index = (frame[2] >> 2) & 0x03
    if version == 1 or layer != 1 or bitrate_index in (0, 15) or rate_index == 3:
        return None
    mpeg1 = version == 3
    bitrate = (BITRATES_V1 if mpeg1 else BITRATES_V2)[bitrate_index] * 1000
    sample_rate = SAMPLE_RATES_V1[rate_index] >> (
        0 if mpeg1 else 1 if version == 2 else 2
    )
    padding = (frame[2] >> 1) & 0x01
    length = (144 if mpeg1 else 72) * bitrate // sample_rate + padding

    mono = frame[3] >> 6 == 3
    side_info = (17 if mono else 32) if mpeg1 else (9 if mono else 17)
    tag_at = FRAME_HEADER_BYTES + side_info
    if frame[tag_at : tag_at + 4] in (b"Xing", b"Info") or (
        frame[FRAME_HEADER_BYTES + 32 : FRAME_HEADER_BYTES + 36] == b"VBRI"
    ):
        return length
    return None
