"""Verify FaceTimeMac ActivityExpandedView Catalyst hook and notch width expansion."""

import platform
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from helpers import SUPPORTED_BUILDS, current_build, write_supported_builds_header

ROOT = HERE.parent
PROVIDERS = ROOT / "src/providers"
FACETIME_FW = "/System/iOSSupport/System/Library/PrivateFrameworks/FaceTimeMac.framework/FaceTimeMac"


@unittest.skipUnless(
    sys.platform == "darwin"
    and platform.machine() == "arm64"
    and current_build() in SUPPORTED_BUILDS,
    f"requires macOS 27.3 beta {' or '.join(SUPPORTED_BUILDS)}",
)
class FaceTimeProviderTests(unittest.TestCase):
    def test_facetime_expanded_view_hook_and_width_adjustment(self):
        sdk = subprocess.check_output(
            ["/usr/bin/xcrun", "--sdk", "macosx", "--show-sdk-path"], text=True
        ).strip()
        target = "arm64e-apple-ios27.2-macabi"
        with tempfile.TemporaryDirectory() as temp:
            tmp = Path(temp)
            write_supported_builds_header(tmp)
            abi_o = tmp / "provider-abi-call.o"
            body_o = tmp / "call-body.o"
            dylib = tmp / "facetime-test.dylib"
            runner = tmp / "facetime-runner.c"
            exe = tmp / "facetime-runner"

            subprocess.run(
                [
                    "/usr/bin/xcrun", "clang", "-target", target, "-isysroot", sdk,
                    "-Wall", "-Wextra", "-Werror",
                    "-DMACISLAND_CATALYST_PROVIDER", "-DMACISLAND_TESTING",
                    "-I", str(tmp),
                    "-c", str(PROVIDERS / "provider-abi.c"), "-o", str(abi_o),
                ],
                check=True,
            )
            subprocess.run(
                [
                    "/usr/bin/xcrun", "clang", "-target", target, "-isysroot", sdk,
                    "-c", str(PROVIDERS / "call-body.S"), "-o", str(body_o),
                ],
                check=True,
            )
            subprocess.run(
                [
                    "/usr/bin/xcrun", "swiftc", "-target", target, "-sdk", sdk,
                    "-Fsystem", f"{sdk}/System/iOSSupport/System/Library/Frameworks",
                    "-module-name", "MacIslandCallTest",
                    "-module-cache-path", str(tmp / "swift-modules"),
                    "-DMACISLAND_TESTING", "-O", "-emit-library",
                    str(PROVIDERS / "facetime.swift"),
                    str(abi_o), str(body_o),
                    "-o", str(dylib),
                ],
                check=True,
            )

            runner.write_text(
                f"""#include <dlfcn.h>
#include <stdio.h>
int main(void) {{
    if (!dlopen("{FACETIME_FW}", RTLD_NOW | RTLD_GLOBAL)) {{
        fprintf(stderr, "dlopen FaceTimeMac failed: %s\\n", dlerror());
        return 1;
    }}
    void *h = dlopen("{dylib.as_posix()}", RTLD_NOW);
    if (!h) {{
        fprintf(stderr, "dlopen facetime-test.dylib failed: %s\\n", dlerror());
        return 1;
    }}
    int (*self_test)(void) = (int (*)(void))dlsym(h, "mi_facetime_self_test");
    if (!self_test) {{
        fprintf(stderr, "missing mi_facetime_self_test\\n");
        return 1;
    }}
    int rc = self_test();
    printf("facetime_self_test=%d\\n", rc);
    return rc == 1 ? 0 : 1;
}}
""",
                encoding="utf-8",
            )
            subprocess.run(
                [
                    "/usr/bin/xcrun", "clang", "-target", target, "-isysroot", sdk,
                    "-Wall", "-Wextra", "-Werror",
                    str(runner), "-o", str(exe),
                ],
                check=True,
            )
            result = subprocess.run([str(exe)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("facetime_self_test=1", result.stdout)


if __name__ == "__main__":
    unittest.main()
