"""Verify AirDropUI AirDropModernReadyForOpenView hook and top-padding notch clearance."""

from pathlib import Path
import sys
import unittest

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from helpers import requires_supported_build, run_provider_self_test

AIRDROP_EXE = "/System/Library/CoreServices/AirDropUI.app/Contents/MacOS/AirDropUI"


@requires_supported_build
class AirDropProviderTests(unittest.TestCase):
    def test_airdrop_ready_for_open_hook_and_top_padding_adjustment(self):
        self.assertEqual(run_provider_self_test("airdrop", AIRDROP_EXE), 1)


if __name__ == "__main__":
    unittest.main()
