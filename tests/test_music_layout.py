"""Layout checks that also run on macOS CI without any private frameworks."""

from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from helpers import PROVIDERS, ROOT


@unittest.skipUnless(sys.platform == "darwin", "requires the macOS Swift toolchain")
class MusicLayoutTests(unittest.TestCase):
    def test_notch_matching_and_music_header_placement(self):
        with tempfile.TemporaryDirectory() as tmp:
            probe = Path(tmp) / "layout-probe"
            subprocess.run([
                "/usr/bin/xcrun", "swiftc", "-module-cache-path", str(Path(tmp) / "modules"),
                str(PROVIDERS / "notch-geometry.swift"), str(PROVIDERS / "music-geometry.swift"),
                str(ROOT / "tests/music-layout-probe.swift"), "-o", str(probe),
            ], check=True)
            subprocess.run([str(probe)], check=True)
