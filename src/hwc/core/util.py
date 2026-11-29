from __future__ import annotations

import hashlib
import random


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def rand_value(rng: random.Random, width: int) -> int:
    """Uniform random with ~15% edge-case bias (0, 1, max, msb, alternating patterns)."""
    mask = (1 << width) - 1
    if rng.random() < 0.15:
        pool = [0, 1, mask, mask >> 1, 1 << (width - 1), 0x5555555555555555 & mask, 0xAAAAAAAAAAAAAAAA & mask]
        return rng.choice(pool) & mask
    return rng.getrandbits(width)


def fmt_num(x: float) -> str:
    return f"{x:g}"