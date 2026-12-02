"""The client's view of the incident.

Everything the drill reports about detection and recovery is measured from
here, not from the cluster's own status. Argo CD calling an Application
``Healthy`` and a customer being able to check out are different claims, and
the gap between them is part of what an incident costs.
"""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from dataclasses import dataclass, field


@dataclass
class Sample:
    t: float
    ok: bool
    status: int | None
    reason: str | None


@dataclass
class Probe:
    """A load generator that is also the detector.

    ``window_seconds`` and ``error_threshold`` are an SLO burn rule in the
    small: the same shape as a Prometheus alert on
    ``rate(checkout_errors_total[30s]) / rate(checkout_requests_total[30s])``,
    evaluated client-side so the drill measures user-visible failure rather
    than a scrape that may itself be delayed.
    """

    url: str
    rate_per_second: float = 10.0
    window_seconds: float = 10.0
    error_threshold: float = 0.10
    timeout: float = 2.0

    samples: list[Sample] = field(default_factory=list)
    _window: deque[Sample] = field(default_factory=deque)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _stop: threading.Event = field(default_factory=threading.Event)
    _thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)

    def _loop(self) -> None:
        interval = 1.0 / self.rate_per_second
        while not self._stop.is_set():
            started = time.time()
            s = self._one(started)
            with self._lock:
                self.samples.append(s)
                self._window.append(s)
                cutoff = started - self.window_seconds
                while self._window and self._window[0].t < cutoff:
                    self._window.popleft()
            sleep = interval - (time.time() - started)
            if sleep > 0:
                self._stop.wait(sleep)

    def _one(self, t: float) -> Sample:
        req = urllib.request.Request(self.url, method="POST", data=b"{}")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as res:
                res.read(512)  # drain, so the connection can be reused
                return Sample(t, 200 <= res.status < 300, res.status, None)
        except urllib.error.HTTPError as e:
            reason = None
            try:
                reason = json.loads(e.read(512)).get("reason")
            except Exception:
                pass
            return Sample(t, False, e.code, reason)
        except Exception as e:  # connection refused, no endpoints, DNS, timeout
            return Sample(t, False, None, type(e).__name__)

    # ------------------------------------------------------------------ state

    def error_rate(self) -> float:
        with self._lock:
            w = list(self._window)
        if len(w) < 5:  # too few samples to call it either way
            return 0.0
        return sum(1 for s in w if not s.ok) / len(w)

    def is_breaching(self) -> bool:
        return self.error_rate() > self.error_threshold

    def is_healthy(self) -> bool:
        with self._lock:
            w = list(self._window)
        return len(w) >= 5 and all(s.ok for s in w)

    def wait_for(self, predicate, timeout: float, poll: float = 0.25) -> float | None:
        """Seconds until ``predicate()`` holds, or None if it never did."""
        start = time.time()
        while time.time() - start < timeout:
            if predicate():
                return round(time.time() - start, 2)
            time.sleep(poll)
        return None

    def slice_stats(self, t0: float, t1: float) -> dict:
        with self._lock:
            w = [s for s in self.samples if t0 <= s.t <= t1]
        if not w:
            return {"requests": 0, "errors": 0, "error_rate": 0.0}
        errs = [s for s in w if not s.ok]
        reasons: dict[str, int] = {}
        for s in errs:
            key = s.reason or (f"http_{s.status}" if s.status else "transport")
            reasons[key] = reasons.get(key, 0) + 1
        return {
            "requests": len(w),
            "errors": len(errs),
            "error_rate": round(len(errs) / len(w), 4),
            "failure_reasons": reasons,
        }
