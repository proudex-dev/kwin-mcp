"""Shared validation for monotonic deadlines across IPC boundaries."""

import math
from typing import TypeGuard


def valid_deadline(value: object) -> TypeGuard[float]:
    if type(value) is not int and type(value) is not float:
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False
