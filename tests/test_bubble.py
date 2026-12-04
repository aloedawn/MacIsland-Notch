"""Verify the detached mitosis bubble scales to its target diameter without moving off the island's axis."""

import platform
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
ISLAND_DIR = ROOT / "src/island"


@unittest.skipUnless(sys.platform == "darwin" and platform.machine() == "arm64", "requires Apple Silicon macOS")
class DetachedBubbleTests(unittest.TestCase):
    def test_bubble_transform_geometry(self):
        with tempfile.TemporaryDirectory() as temp:
            executable = Path(temp) / "bubble-probe"
            subprocess.run(
                [
                    "/usr/bin/xcrun", "clang", "-target", "arm64e-apple-macos27.2",
                    "-fobjc-arc", "-Wall", "-Wextra", "-Werror",
                    "-DMACISLAND_TESTING",
                    "-I", str(ISLAND_DIR),
                    str(ISLAND_DIR / "bubble.m"),
                    str(HERE / "bubble-probe.m"),
                    "-framework", "AppKit",
                    "-framework", "QuartzCore",
                    "-o", str(executable),
                ],
                check=True,
            )
            result = subprocess.run([str(executable)], capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("bubble=ok", result.stdout)


if __name__ == "__main__":
    unittest.main()
