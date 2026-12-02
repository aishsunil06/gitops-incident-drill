"""Tests for the parts of the drill that decide what the numbers mean.

The drill's conclusions rest on two judgements: when the detector says the
service is breaching, and how an incident window is summarised afterwards.
Both are worth pinning, because a drift in either would change every figure in
docs/findings.md without anything appearing to fail.
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "drill"))

from probe import Probe, Sample  # noqa: E402


def seeded(samples):
    p = Probe(url="http://unused.invalid/checkout")
    p.samples = list(samples)
    p._window.extend(samples)
    return p


class DetectorTests(unittest.TestCase):
    def test_too_few_samples_is_not_a_breach(self):
        # Four failures in a row is alarming but not yet evidence; the detector
        # must not fire before it has a window worth reading.
        p = seeded([Sample(t=i, ok=False, status=500, reason="injected") for i in range(4)])
        self.assertEqual(p.error_rate(), 0.0)
        self.assertFalse(p.is_breaching())

    def test_breach_above_the_threshold(self):
        s = [Sample(t=i, ok=i >= 2, status=None, reason=None) for i in range(10)]
        p = seeded(s)
        self.assertAlmostEqual(p.error_rate(), 0.2)
        self.assertTrue(p.is_breaching())

    def test_below_the_threshold_is_not_a_breach(self):
        s = [Sample(t=i, ok=i != 0, status=None, reason=None) for i in range(20)]
        p = seeded(s)
        self.assertAlmostEqual(p.error_rate(), 0.05)
        self.assertFalse(p.is_breaching())

    def test_healthy_requires_every_sample_in_the_window(self):
        clean = [Sample(t=i, ok=True, status=200, reason=None) for i in range(10)]
        self.assertTrue(seeded(clean).is_healthy())

        one_bad = clean[:-1] + [Sample(t=9, ok=False, status=500, reason="injected")]
        self.assertFalse(seeded(one_bad).is_healthy())


class ImpactTests(unittest.TestCase):
    def test_slice_counts_and_attributes_failures(self):
        s = (
            [Sample(t=1.0, ok=True, status=200, reason=None)] * 3
            + [Sample(t=2.0, ok=False, status=500, reason="dns")] * 4
            + [Sample(t=3.0, ok=False, status=500, reason="injected")] * 3
        )
        p = seeded(s)
        stats = p.slice_stats(0.0, 10.0)
        self.assertEqual(stats["requests"], 10)
        self.assertEqual(stats["errors"], 7)
        self.assertEqual(stats["error_rate"], 0.7)
        self.assertEqual(stats["failure_reasons"], {"dns": 4, "injected": 3})

    def test_slice_respects_its_bounds(self):
        s = [Sample(t=float(i), ok=True, status=200, reason=None) for i in range(10)]
        self.assertEqual(seeded(s).slice_stats(2.0, 4.0)["requests"], 3)

    def test_empty_slice_is_not_an_error(self):
        self.assertEqual(seeded([]).slice_stats(0.0, 1.0)["requests"], 0)


class TransportFailureTests(unittest.TestCase):
    def test_transport_errors_are_labelled_not_dropped(self):
        # Connection refused while every pod is unready is a user-visible
        # failure, and counting it as "no data" would understate the outage.
        s = [Sample(t=float(i), ok=False, status=None, reason="URLError") for i in range(6)]
        stats = seeded(s).slice_stats(0.0, 10.0)
        self.assertEqual(stats["error_rate"], 1.0)
        self.assertEqual(stats["failure_reasons"], {"URLError": 6})


if __name__ == "__main__":
    unittest.main()
