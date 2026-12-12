"""Backend generation and fencing for coordinated gateway input."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Lock
from uuid import uuid4


class SupersededError(RuntimeError):
    """A newer transaction or backend generation owns input."""


class InputFence:
    def __init__(self) -> None:
        self.generation = uuid4().hex
        self._highest = 0
        self._lock = Lock()

    def advance(self, generation: str, token: int) -> None:
        with self._lock:
            if generation != self.generation or token < self._highest:
                raise SupersededError("superseded")
            self._highest = token

    @contextmanager
    def key(self, token: int) -> Iterator[None]:
        with self._lock:
            if token != self._highest:
                raise SupersededError("superseded")
            yield


active: ContextVar[tuple[InputFence, int] | None] = ContextVar("input_fence", default=None)


@contextmanager
def key_fence() -> Iterator[None]:
    binding = active.get()
    if binding is None:
        yield
    else:
        fence, token = binding
        with fence.key(token):
            yield
