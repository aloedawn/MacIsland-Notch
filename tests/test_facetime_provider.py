"""Verify FaceTimeMac ActivityExpandedView Catalyst hook and notch width expansion."""

from pathlib import Path
import sys
import unittest

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from helpers import requires_supported_build, run_provider_self_test

FACETIME_FW = "/System/iOSSupport/System/Library/PrivateFrameworks/FaceTimeMac.framework/FaceTimeMac"


@requires_supported_build
class FaceTimeProviderTests(unittest.TestCase):
    def test_facetime_expanded_view_hook_and_width_adjustment(self):
        self.assertEqual(run_provider_self_test("facetime", FACETIME_FW, catalyst=True), 1)


if __name__ == "__main__":
    unittest.main()
