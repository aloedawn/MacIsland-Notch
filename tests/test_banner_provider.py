"""Verify ControlCenter CenterHUDBannerContainer hook and battery banner width logic."""

from pathlib import Path
import sys
import unittest

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from helpers import requires_supported_build, run_provider_self_test

BANNER_FW = "/System/Library/PrivateFrameworks/SystemBannerUI.framework/SystemBannerUI"


@requires_supported_build
class BannerProviderTests(unittest.TestCase):
    def test_banner_hook_and_frame_widening_walker(self):
        self.assertEqual(run_provider_self_test("banner", BANNER_FW), 1)


if __name__ == "__main__":
    unittest.main()
