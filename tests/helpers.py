"""Shared test helpers for build gates, loader loading, and SDK discovery."""

from pathlib import Path
import os
import platform
import subprocess
import sys
import tempfile
import types
import unittest


ROOT = Path(__file__).resolve().parents[1]
LOADER_PATH = ROOT / "src/loader/loader.py"
PROVIDERS = ROOT / "src/providers"


# scripts/validate_build.py sets this so the real-framework tests run on a
# candidate beta build instead of skipping behind the allowlist.
CANDIDATE_BUILD = os.environ.get("MACISLAND_CANDIDATE_BUILD", "").strip()


def load_loader_module():
    module = types.ModuleType("embedded_loader")
    source = LOADER_PATH.read_text(encoding="utf-8")
    sys.path.insert(0, str(LOADER_PATH.parent))
    try:
        exec(compile(source, str(LOADER_PATH), "exec"), module.__dict__)
    finally:
        sys.path.pop(0)
    if CANDIDATE_BUILD and CANDIDATE_BUILD not in module.SUPPORTED_BUILDS:
        module.SUPPORTED_BUILDS = (*module.SUPPORTED_BUILDS, CANDIDATE_BUILD)
    return module


SUPPORTED_BUILDS = load_loader_module().SUPPORTED_BUILDS


def current_build() -> str:
    if sys.platform != "darwin":
        return ""
    return subprocess.run(
        ["/usr/sbin/sysctl", "-n", "kern.osversion"],
        capture_output=True,
        text=True,
    ).stdout.strip()


def write_supported_builds_header(directory: Path) -> Path:
    loader = load_loader_module()
    header = directory / "supported-builds.h"
    header.write_text(loader.format_supported_builds_header(), encoding="utf-8")
    return header


def macosx_sdk_path() -> str:
    return subprocess.check_output(
        ["/usr/bin/xcrun", "--sdk", "macosx", "--show-sdk-path"],
        text=True,
    ).strip()


def requires_supported_build(test_item):
    """Skip tests that patch real Apple frameworks unless this Mac runs a verified build."""
    return unittest.skipUnless(
        sys.platform == "darwin"
        and platform.machine() == "arm64"
        and current_build() in SUPPORTED_BUILDS,
        f"requires macOS 27.3 beta {' or '.join(SUPPORTED_BUILDS)}",
    )(test_item)


MACOS_TARGET = "arm64e-apple-macos27.2"
CATALYST_TARGET = "arm64e-apple-ios27.2-macabi"
# Keep both lists in step with the swiftc calls in src/installer/runner.sh.
MACOS_PROVIDER_SOURCES = tuple(
    PROVIDERS / name for name in (
        "notch-geometry.swift", "music-geometry.swift", "reflection.swift", "witness.swift", "music.swift", "music-layout.swift",
        "clock.swift", "banner.swift", "airdrop.swift",
    )
)
CATALYST_PROVIDER_SOURCES = tuple(
    PROVIDERS / name for name in ("notch-geometry.swift", "reflection.swift", "facetime.swift")
)

SELF_TEST_RUNNER = """#include <dlfcn.h>
#include <stdio.h>
int main(int argc, char **argv) {
    if (argc != 4) return 2;
    if (!dlopen(argv[1], HOST_FLAGS)) {
        fprintf(stderr, "dlopen %s failed: %s\\n", argv[1], dlerror());
        return 1;
    }
    void *h = dlopen(argv[2], RTLD_NOW);
    if (!h) {
        fprintf(stderr, "dlopen %s failed: %s\\n", argv[2], dlerror());
        return 1;
    }
    int (*self_test)(void) = (int (*)(void))dlsym(h, argv[3]);
    if (!self_test) {
        fprintf(stderr, "missing %s\\n", argv[3]);
        return 1;
    }
    printf("self_test=%d\\n", self_test());
    return 0;
}
"""


def run_provider_self_test(name, host_binary, *, catalyst=False, extra_sources=()):
    """Build the provider library, load it beside ``host_binary`` and run its self test.

    Returns the self test's result; raises AssertionError if it could not run.
    """
    if catalyst:
        sdk = macosx_sdk_path()
        target, sources, body = CATALYST_TARGET, CATALYST_PROVIDER_SOURCES, "call-body.S"
        clang_flags = ["-isysroot", sdk]
        abi_flags = ["-DMACISLAND_CATALYST_PROVIDER"]
        swift_flags = ["-sdk", sdk, "-Fsystem", f"{sdk}/System/iOSSupport/System/Library/Frameworks"]
        link_flags = []
        host_flags = "RTLD_NOW | RTLD_GLOBAL"
    else:
        target, sources, body = MACOS_TARGET, MACOS_PROVIDER_SOURCES, "provider-body.S"
        clang_flags = abi_flags = swift_flags = []
        link_flags = ["-Xlinker", "-undefined", "-Xlinker", "dynamic_lookup"]
        host_flags = "RTLD_LAZY"

    with tempfile.TemporaryDirectory() as temp:
        tmp = Path(temp)
        write_supported_builds_header(tmp)
        abi_o, body_o = tmp / "provider-abi.o", tmp / "provider-body.o"
        dylib, runner, exe = tmp / f"{name}-test.dylib", tmp / "runner.c", tmp / "runner"
        clang = ["/usr/bin/xcrun", "clang", "-target", target, *clang_flags]
        warnings = ["-Wall", "-Wextra", "-Werror"]

        subprocess.run(
            [*clang, *warnings, *abi_flags, "-DMACISLAND_TESTING", "-I", str(tmp),
             "-c", str(PROVIDERS / "provider-abi.c"), "-o", str(abi_o)],
            check=True,
        )
        subprocess.run([*clang, "-c", str(PROVIDERS / body), "-o", str(body_o)], check=True)
        subprocess.run(
            ["/usr/bin/xcrun", "swiftc", "-target", target, *swift_flags,
             "-module-name", f"MacIsland{name.capitalize()}Test",
             "-module-cache-path", str(tmp / "swift-modules"),
             "-DMACISLAND_TESTING", "-O", "-emit-library",
             *map(str, (*sources, *extra_sources, abi_o, body_o)),
             *link_flags, "-o", str(dylib)],
            check=True,
        )
        runner.write_text(SELF_TEST_RUNNER, encoding="utf-8")
        subprocess.run([*clang, *warnings, f"-DHOST_FLAGS={host_flags}", str(runner), "-o", str(exe)], check=True)
        result = subprocess.run(
            [str(exe), host_binary, str(dylib), f"mi_{name}_self_test"], capture_output=True, text=True)
        output = result.stdout + result.stderr
        lines = [line for line in result.stdout.splitlines() if line.startswith("self_test=")]
        if result.returncode != 0 or len(lines) != 1:
            raise AssertionError(f"{name} self test did not run (status {result.returncode}):\n{output}")
        return int(lines[0].partition("=")[2])
