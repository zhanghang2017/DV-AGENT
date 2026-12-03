"""Monotonic task duration, excluding permission waits."""
import time
from .context import now


class ResponseClock:
    def __init__(self, elapsed_ms=0):
        self.elapsed_ms = max(0, elapsed_ms)
        self.anchor = time.monotonic()
        self.status = 'running'

    def snapshot(self, status):
        current = time.monotonic()
        if self.status in ('pending', 'running'):
            self.elapsed_ms += max(0, current - self.anchor) * 1000
        self.anchor, self.status = current, status
        return {'elapsedMs': int(self.elapsed_ms), 'sampledAt': now()}
