import logging
import os
import time

logger = logging.getLogger(__name__)

_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_TIME_LEN = 10
_RAND_LEN = 16


def _encode(value: int, length: int) -> str:
    chars = []
    for _ in range(length):
        value, rem = divmod(value, 32)
        chars.append(_ALPHABET[rem])
    return "".join(reversed(chars))


def new_id(prefix: str) -> str:
    ts = _encode(int(time.time() * 1000), _TIME_LEN)
    rand = _encode(int.from_bytes(os.urandom(10), "big"), _RAND_LEN)
    return f"{prefix}_{ts}{rand}"
