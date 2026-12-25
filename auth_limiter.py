"""Slows password guessing. Kept in memory, per server process."""
import threading
import time


class FailureLimiter:
    def __init__(self, max_failures=10, window=600, lock_seconds=30, clock=time.time):
        self.max_failures, self.window, self.lock_seconds = max_failures, window, lock_seconds
        self.clock = clock
        self._failures, self._locked = {}, {}
        self._guard = threading.Lock()

    def wait(self, client: str) -> int:
        """Seconds this client must still wait; 0 when it may try."""
        with self._guard:
            left = self._locked.get(client, 0) - self.clock()
            if left <= 0:
                self._locked.pop(client, None)
                return 0
            return int(left) + 1

    def fail(self, client: str) -> int:
        """Records a wrong password. Returns the lock time when this one locks."""
        with self._guard:
            now = self.clock()
            recent = [t for t in self._failures.get(client, []) if t > now - self.window]
            recent.append(now)
            if len(recent) >= self.max_failures:
                self._failures.pop(client, None)
                self._locked[client] = now + self.lock_seconds
                return self.lock_seconds
            self._failures[client] = recent
            return 0

    def reset(self):
        with self._guard:
            self._failures.clear()
            self._locked.clear()
