"""Verify ClockAngel witness patching and IntegratedObstruction_V1 host sizing."""

from pathlib import Path
import sys
import unittest

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from helpers import requires_supported_build, run_provider_self_test

CLOCK_EXE = "/System/Library/CoreServices/ClockAngel.app/Contents/MacOS/ClockAngel"


@requires_supported_build
class ClockProviderTests(unittest.TestCase):
    def test_clock_host_widens_from_integrated_obstruction_v1_when_legacy_rect_is_zero(self):
        result = run_provider_self_test("clock", CLOCK_EXE, extra_sources=[HERE / "clock-self-test.swift"])
        self.assertIn(result, (1, 2))


if __name__ == "__main__":
    unittest.main()
