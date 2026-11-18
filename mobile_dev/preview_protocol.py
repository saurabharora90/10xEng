"""Validate bounded binary video and PCM messages shared by both preview relays."""

import math
import struct


def valid_packet(data: bytes) -> bool:
    if not 9 < len(data) <= 4_000_000:
        return False
    if data[0] in (1, 2, 3):
        return True
    if data[0] != 4 or not 14 < len(data) <= 131_072:
        return False
    _, timestamp, rate, channels = struct.unpack(">BdIB", data[:14])
    if not math.isfinite(timestamp) or not 0 <= timestamp <= 9_007_199_254_740:
        return False
    if not 8000 <= rate <= 192000 or channels not in (1, 2):
        return False
    frame_bytes = channels * 4
    return (len(data) - 14) % frame_bytes == 0 and 1 <= (len(data) - 14) // frame_bytes <= 8192
