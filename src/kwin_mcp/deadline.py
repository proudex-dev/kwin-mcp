"""Shared validation for monotonic deadlines across IPC boundaries."""

import math
from typing import TypeGuard


def valid_deadline(value: object) -> TypeGuard[float]:
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False
