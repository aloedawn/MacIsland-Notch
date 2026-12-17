"""Inject the Dynamic Island interposer into MenuBarAgent and keep it applied."""

import argparse
from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import json
import os
from pathlib import Path
import re
import select
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional, Tuple


LAUNCHCTL = "/bin/launchctl"
SERVICE = f"gui/{os.getuid()}/com.apple.MenuBarAgent"
ENVIRONMENT_KEY = "DYLD_INSERT_LIBRARIES"
LIBRARY = str(Path.home() / "Library/MacIsland/island.dylib")
ALLOW_UNVERIFIED_ENV = "MACISLAND_ALLOW_UNVERIFIED_BUILD"
ALLOW_UNVERIFIED_FILE_NAME = "allow-unverified"
# Single source of truth for verified OS builds. Every native hook resolves
# symbols and verifies layouts at runtime; this list gates checked builds.
SUPPORTED_BUILDS = ("26C5035r", "26C5047e", "26C5056a", "26C60", "26D5036g")
MENUBAR_EXE = "/System/Library/CoreServices/MenuBarAgent.app/Contents/MacOS/MenuBarAgent"
MUSIC_EXE = "/System/Library/CoreServices/MediaRemoteUIService.app/Contents/MacOS/MediaRemoteUIService"
CLOCK_EXE = "/System/Library/CoreServices/ClockAngel.app/Contents/MacOS/ClockAngel"
SPOTLIGHT_EXE = "/System/Applications/Siri AI.app/Contents/MacOS/Siri AI"
CONTROLCENTER_EXE = "/System/Library/CoreServices/ControlCenter.app/Contents/MacOS/ControlCenter"
AIRDROP_EXE = "/System/Library/CoreServices/AirDropUI.app/Contents/MacOS/AirDropUI"
FACETIME_EXE = "/System/Library/CoreServices/MacInCallService.app/Contents/MacOS/MacInCallService"
CPU_TYPE_ARM64 = 0x0100000C
CPU_TYPE_X86_64 = 0x01000007
ARM64E_SUBTYPES = {2: "arm64e", 12: "arm64e.x1"}
AUDIT_FLAG_NAME = "scene-audit.enabled"
AUDIT_LOG_NAME = "scene-audit.jsonl"
DEFAULT_NOTCH_CLEARANCE = 12.0
TARGET_EXPANDED_WING_CONTENT = 52.0
AIRDROP_CARD_WIDTH = 274.0
AIRDROP_SHOULDER_SPAN = 54.0
AIRDROP_OBSTRUCTION_CLEARANCE = 16.0
# Readiness is read through a fresh debugger attachment. Wait progressively,
# rather than attaching repeatedly while the provider's main queue is busy.
PROVIDER_READY_DELAYS = (0.15, 0.35, 0.75, 1.5, 2.5)
# Automatic reapplication budget per component. A patch that makes a service
# crash repeatedly must not turn into an endless restart loop.
REAPPLY_LIMIT = 3
# LLDB bounds each injected call itself (-t, microseconds) and then restores the
# thread. The outer limit only catches an LLDB that hangs; it must stay far
# above attach time on a loaded system, because killing LLDB while a call is in
# flight leaves the hijacked thread returning into the executable's entry
# point (LLDB's call return address), which re-runs main() inside the provider.
PROVIDER_EXPR_TIMEOUT_US = 10_000_000
PROVIDER_LLDB_TIMEOUT = 180
# Automatic provider attaches wait while the 1-minute load average exceeds
# this many runnable threads per CPU (indexing right after an OS update).
HIGH_LOAD_PER_CPU = 2.0
# AirDropUI and MacInCallService start only when someone AirDrops to this Mac
# or calls it, and the prompt they show is what the user is about to click.
# Each provider attach stops the process for seconds (two attaches per patch),
# so a fresh on-demand provider is left alone until it has run this long.
ON_DEMAND_SETTLE_SECONDS = 120
REAPPLY_WINDOW = 15 * 60
WATCH_LOG_PREDICATE = (
    'process == "MenuBarAgent" AND subsystem == "com.apple.FrontBoard" '
    'AND eventMessage CONTAINS "Client process connected"'
)
WATCH_FALLBACK_INTERVAL = 30.0
WATCH_DEBOUNCE = 0.2


@dataclass(frozen=True)
class ProviderSpec:
    name: str
    executable: str
    bundle: str
    pid_getter_name: str
    launch_on_install: bool = False
    restart_on_stop: bool = False
    stop_notice: Optional[str] = None
    library_name: str = "notch-music.dylib"
    container_bundle: Optional[str] = None
    on_demand: bool = False


PROVIDERS = (
    ProviderSpec(
        "music", MUSIC_EXE, "com.apple.MediaRemoteUIService", "music_pid",
        launch_on_install=True,
    ),
    ProviderSpec(
        "clock", CLOCK_EXE, "com.apple.ClockAngel", "clock_pid",
        launch_on_install=True,
        restart_on_stop=True,
    ),
    ProviderSpec(
        "spotlight", SPOTLIGHT_EXE, "com.apple.campo", "spotlight_pid",
        stop_notice="Stopped patched Spotlight",
    ),
    ProviderSpec(
        "banner", CONTROLCENTER_EXE, "com.apple.controlcenter", "banner_pid",
    ),
    ProviderSpec(
        "airdrop", AIRDROP_EXE, "com.apple.Sharing.AirDropUI", "airdrop_pid",
        on_demand=True,
    ),
    ProviderSpec(
        "facetime", FACETIME_EXE, "com.apple.InCallService", "facetime_pid",
        library_name="notch-call.dylib",
        container_bundle="com.apple.InCallService",
        on_demand=True,
    ),
)
MANAGED_COMPONENTS = ("menubar", *(spec.name for spec in PROVIDERS))
PROVIDER_LOG_TOKENS = (
    ("MediaRemoteUIService", "music"),
    ("ClockAngel", "clock"),
    ("com.apple.campo", "spotlight"),
    ("Siri AI", "spotlight"),
    ("com.apple.controlcenter", "banner"),
    ("com.apple.sharing.airdropui", "airdrop"),
    ("AirDropUI", "airdrop"),
    ("com.apple.InCallService", "facetime"),
    ("MacInCallService", "facetime"),
)


class TaintedProviderError(RuntimeError):
    """LLDB was killed while it may have been running code inside a provider."""


def system_overloaded(load=None, cpus=None):
    if load is None:
        try:
            load = os.getloadavg()[0]
        except OSError:
            return False
    if cpus is None:
        cpus = os.cpu_count() or 1
    return load > HIGH_LOAD_PER_CPU * cpus


def log(message, *, error=False):
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{stamp}] {message}", file=sys.stderr if error else sys.stdout, flush=True)


def state_path():
    return Path(LIBRARY).with_name("loader-state.json")


def load_state():
    try:
        value = json.loads(state_path().read_text())
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def save_state(state):
    path = state_path()
    temporary = path.with_name(path.name + ".next")
    temporary.write_text(json.dumps(state, sort_keys=True))
    temporary.replace(path)


def current_build():
    return subprocess.check_output(["/usr/bin/sw_vers", "-buildVersion"], text=True).strip()


def allow_unverified_path():
    return Path(LIBRARY).with_name(ALLOW_UNVERIFIED_FILE_NAME)


def has_persisted_allow_unverified():
    path = allow_unverified_path()
    try:
        info = path.lstat()
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and not (info.st_mode & 0o022)


def unverified_build_source(env=None):
    source = os.environ if env is None else env
    if ALLOW_UNVERIFIED_ENV in source:
        value = source.get(ALLOW_UNVERIFIED_ENV, "").strip().lower()
        return "env" if value in ("1", "true", "yes") else None
    return "persisted" if has_persisted_allow_unverified() else None


def allow_unverified_build(env=None):
    return unverified_build_source(env=env) is not None


def unverified_build_reason():
    source = unverified_build_source()
    if source == "env":
        return f"{ALLOW_UNVERIFIED_ENV} is enabled"
    if source == "persisted":
        return "persisted unverified-build setting is enabled"
    return None


def format_unverified_status(source=None):
    active = unverified_build_source() if source is None else source
    if active == "env":
        return f"unverified; allowed by {ALLOW_UNVERIFIED_ENV}"
    if active == "persisted":
        return "unverified; allowed by persisted install setting"
    return "unsupported"


def is_supported_build(build=None):
    return (current_build() if build is None else build) in SUPPORTED_BUILDS


def format_supported_builds_header():
    builds = ", ".join(json.dumps(build) for build in SUPPORTED_BUILDS)
    return f"#pragma once\n#define MACISLAND_SUPPORTED_BUILDS_LIST {builds}\n"


def _arch_name_for_cpu(cpu_type, cpu_subtype):
    masked = cpu_subtype & 0xFFFFFF
    if cpu_type == CPU_TYPE_ARM64:
        if masked == 0:
            return "arm64"
        return ARM64E_SUBTYPES.get(masked, f"arm64(subtype={masked})")
    if cpu_type == CPU_TYPE_X86_64:
        return "x86_64"
    return f"cpu(0x{cpu_type:x},0x{masked:x})"


def macho_slices(path):
    # type: (Path) -> List[str]
    """Return Mach-O architecture slice names for a thin or fat binary."""
    try:
        with Path(path).open("rb") as handle:
            head = handle.read(16)
            if len(head) < 12:
                return []
            magic_be = struct.unpack_from(">I", head, 0)[0]
            magic_le = struct.unpack_from("<I", head, 0)[0]
            if magic_le == 0xFEEDFACF:
                cpu_type, cpu_subtype = struct.unpack_from("<II", head, 4)
                return [_arch_name_for_cpu(cpu_type, cpu_subtype)]
            if magic_be == 0xFEEDFACF:
                cpu_type, cpu_subtype = struct.unpack_from(">II", head, 4)
                return [_arch_name_for_cpu(cpu_type, cpu_subtype)]
            if magic_be in (0xCAFEBABE, 0xCAFEBABF):
                nfat = struct.unpack_from(">I", head, 4)[0]
                if nfat > 32:
                    return []
                entry_size = 20 if magic_be == 0xCAFEBABE else 32
                handle.seek(8)
                table = handle.read(nfat * entry_size)
                if len(table) < nfat * entry_size:
                    return []
                slices = []
                for idx in range(nfat):
                    cpu_type, cpu_subtype = struct.unpack_from(">II", table, idx * entry_size)
                    name = _arch_name_for_cpu(cpu_type, cpu_subtype)
                    if name not in slices:
                        slices.append(name)
                return slices
    except OSError:
        return []
    return []


def detect_executable_arch(executable=MENUBAR_EXE):
    # type: (str) -> Dict[str, Any]
    """Detect the arm64e slice macOS selects for executable (supports arm64e and arm64e.x1)."""
    exe_path = Path(executable)
    available = macho_slices(exe_path)
    if sys.platform == "darwin" and exe_path.is_file():
        swift = (
            "import Darwin\n"
            "typealias BestSlice = @convention(c) ("
            "UnsafePointer<CChar>, @convention(block) (UnsafeRawPointer, UInt64, Int) -> Void"
            ") -> Int32\n"
            "guard let sym = dlsym(dlopen(nil, RTLD_NOW), \"macho_best_slice\") else { exit(2) }\n"
            "let bestSlice = unsafeBitCast(sym, to: BestSlice.self)\n"
            "let status = CommandLine.arguments[1].withCString { p in\n"
            "  bestSlice(p) { header, _, _ in\n"
            "    let cpu = header.load(fromByteOffset: 4, as: UInt32.self)\n"
            "    let subtype = header.load(fromByteOffset: 8, as: UInt32.self) & 0xffffff\n"
            "    print(cpu, subtype)\n"
            "  }\n"
            "}\n"
            "exit(status)\n"
        )
        try:
            probe = subprocess.run(
                ["/usr/bin/xcrun", "swift", "-e", swift, str(exe_path)],
                capture_output=True, text=True, timeout=15,
            )
            parts = (probe.stdout or "").strip().split()
            if probe.returncode == 0 and len(parts) == 2 and all(p.isdecimal() for p in parts):
                cpu_type, cpu_subtype = int(parts[0]), int(parts[1])
                arch = _arch_name_for_cpu(cpu_type, cpu_subtype)
                return {
                    "arch": arch,
                    "supported": cpu_type == CPU_TYPE_ARM64 and cpu_subtype in ARM64E_SUBTYPES,
                    "cpu_subtype": cpu_subtype,
                    "available_slices": available,
                    "source": "macho_best_slice",
                }
        except (OSError, subprocess.SubprocessError):
            pass
    arm64e_slices = [s for s in available if s in ARM64E_SUBTYPES.values()]
    if len(arm64e_slices) == 1:
        arch = arm64e_slices[0]
        subtype = 12 if arch == "arm64e.x1" else 2
        return {
            "arch": arch,
            "supported": True,
            "cpu_subtype": subtype,
            "available_slices": available,
            "source": "macho_header",
        }
    return {
        "arch": "arm64e",
        "supported": True,
        "cpu_subtype": 2,
        "available_slices": available,
        "source": "fallback",
    }


def installed_library_arches(target_arch=None):
    # type: (Optional[str]) -> Dict[str, Any]
    island_path = Path(LIBRARY)
    provider_path = island_path.with_name("notch-music.dylib")
    call_path = island_path.with_name("notch-call.dylib")
    island_slices = macho_slices(island_path) if island_path.is_file() else []
    provider_slices = macho_slices(provider_path) if provider_path.is_file() else []
    call_slices = macho_slices(call_path) if call_path.is_file() else []
    mismatch = False
    if target_arch:
        if island_slices and target_arch not in island_slices:
            mismatch = True
        if provider_slices and target_arch not in provider_slices:
            mismatch = True
        if call_slices and target_arch not in call_slices:
            mismatch = True
    return {
        "island": island_slices,
        "provider": provider_slices,
        "call": call_slices,
        "mismatch": mismatch,
    }


def require_supported_build():
    build = current_build()
    if is_supported_build(build):
        return build
    reason = unverified_build_reason()
    if reason:
        log(f"OS build {build} is unverified; continuing because {reason}", error=True)
        return build
    raise RuntimeError(
        f"Unsupported OS build {build} (supported: {', '.join(SUPPORTED_BUILDS)}); "
        f"services left unchanged (set {ALLOW_UNVERIFIED_ENV}=1 or install with --allow-unverified)")


def require_trusted_library(library):
    """Refuse to inject code from a shared-writable or redirected install path."""
    for path, expected in ((library.parent, stat.S_ISDIR), (library, stat.S_ISREG)):
        info = path.lstat()
        if not expected(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise RuntimeError(
                f"{path} must be owned by the current user, not be a symbolic link, "
                "and not be group- or world-writable")


def find_lldb(*, required=True):
    try:
        return subprocess.check_output(["/usr/bin/xcrun", "--find", "lldb"], text=True).strip()
    except (OSError, subprocess.CalledProcessError):
        if required:
            raise RuntimeError("LLDB was not found in the selected developer tools")
        return None


def parse_sip_status(raw_output=None):
    # type: (Optional[str]) -> Dict[str, Any]
    if raw_output is None:
        try:
            raw_output = subprocess.check_output(
                ["/usr/bin/csrutil", "status"], text=True, stderr=subprocess.STDOUT
            )
        except (OSError, subprocess.CalledProcessError) as error:
            raw_output = (error.output or "").strip() if hasattr(error, "output") else ""
            if not raw_output:
                return {
                    "mode": "unknown",
                    "allows_debugging": False,
                    "filesystem_protected": True,
                    "raw": "",
                }
    text = raw_output.strip()
    if re.search(r"status:\s*disabled", text, re.IGNORECASE):
        return {
            "mode": "disabled",
            "allows_debugging": True,
            "filesystem_protected": False,
            "raw": text,
        }
    if re.search(r"Debugging Restrictions:\s*disabled", text, re.IGNORECASE):
        fs_disabled = bool(re.search(r"Filesystem Protections:\s*disabled", text, re.IGNORECASE))
        return {
            "mode": "partial_debug",
            "allows_debugging": True,
            "filesystem_protected": not fs_disabled,
            "raw": text,
        }
    return {
        "mode": "enabled",
        "allows_debugging": False,
        "filesystem_protected": True,
        "raw": text,
    }


def sip_allows_debugging(raw_output=None):
    # type: (Optional[str]) -> bool
    return bool(parse_sip_status(raw_output)["allows_debugging"])


def check_debug_access():
    # type: () -> Dict[str, Any]
    dev_enabled = False
    in_group = False
    dev_raw = ""
    groups_raw = ""
    try:
        dev = subprocess.run(
            ["/usr/sbin/DevToolsSecurity", "-status"],
            capture_output=True, text=True, timeout=5,
        )
        dev_raw = (dev.stdout or "").strip()
        dev_enabled = "currently enabled" in dev_raw
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        grp = subprocess.run(["/usr/bin/id", "-Gn"], capture_output=True, text=True, timeout=5)
        groups_raw = (grp.stdout or "").strip()
        in_group = "_developer" in groups_raw.split()
    except (OSError, subprocess.SubprocessError):
        pass
    return {
        "dev_tools_enabled": dev_enabled,
        "developer_group": in_group,
        "ready": dev_enabled and in_group,
        "dev_tools_status": dev_raw,
    }


def probe_lldb_attach(lldb, *, timeout=15):
    # type: (str, int) -> Tuple[bool, str]
    target = subprocess.Popen(
        ["/bin/sleep", "60"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        try:
            with tempfile.TemporaryDirectory(prefix="macisland-lldb-probe-") as scratch:
                probe = subprocess.run(
                    [
                        lldb, "--no-lldbinit", "--batch",
                        "--attach-pid", str(target.pid),
                        "-O", f"settings set symbols.clang-modules-cache-path {scratch}/modules",
                        "--one-line", "process detach",
                    ],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    timeout=timeout,
                )
        except subprocess.TimeoutExpired:
            return (
                False,
                "LLDB timed out attaching to a test process; approve the Developer Tools Access "
                "prompt or enable password-free debugging (`sudo DevToolsSecurity -enable` and "
                "`_developer` group membership).",
            )
        output = probe.stdout or ""
        if probe.returncode == 0 and "detached" in output:
            return (True, "ok")
        if probe.returncode < 0:
            return (
                False,
                f"LLDB terminated with signal {-probe.returncode}; update Xcode or Command Line "
                "Tools to match macOS 27.",
            )
        lines = [line.strip() for line in output.splitlines() if line.strip()]
        detail = lines[-1] if lines else f"lldb exited with status {probe.returncode}"
        return (False, detail)
    finally:
        try:
            target.kill()
        except OSError:
            pass
        try:
            target.wait(timeout=5)
        except (OSError, subprocess.SubprocessError):
            pass


def detect_displays():
    # type: () -> List[Dict[str, Any]]
    if sys.platform != "darwin":
        return []
    script = """
ObjC.import('AppKit');
ObjC.import('CoreGraphics');
var out = [];
var screens = $.NSScreen.screens;
for (var i = 0; i < screens.count; i++) {
    var s = screens.objectAtIndex(i);
    var num = ObjC.unwrap(s.deviceDescription.objectForKey('NSScreenNumber'));
    var id = Number(num || 0);
    var f = s.frame;
    var top = Number(s.safeAreaInsets.top);
    var notch = null;
    if (top > 0 && s.respondsToSelector('auxiliaryTopLeftArea') && s.respondsToSelector('auxiliaryTopRightArea')) {
        var l = s.auxiliaryTopLeftArea;
        var r = s.auxiliaryTopRightArea;
        var w = Number(r.origin.x) - (Number(l.origin.x) + Number(l.size.width));
        if (w > 0) notch = [Math.round(w * 100) / 100, Math.round(top * 100) / 100];
    }
    out.push({
        id: id,
        builtin: Boolean($.CGDisplayIsBuiltin(id)),
        width: Number(f.size.width),
        height: Number(f.size.height),
        scale: Number(s.backingScaleFactor),
        notch: notch
    });
}
JSON.stringify(out);
"""
    try:
        res = subprocess.run(
            ["/usr/bin/osascript", "-l", "JavaScript", "-e", script],
            capture_output=True, text=True, timeout=10, check=True,
        )
        parsed = json.loads(res.stdout or "[]")
        return parsed if isinstance(parsed, list) else []
    except (OSError, subprocess.SubprocessError, ValueError):
        return []


def process_identity(pid):
    """PID plus start time, so a reused PID is never mistaken for a patched one."""
    if not pid:
        return None
    result = subprocess.run(["/bin/ps", "-p", str(pid), "-o", "lstart="],
                            capture_output=True, text=True)
    start = result.stdout.strip()
    return f"{pid}@{start}" if result.returncode == 0 and start else None


def process_age(pid):
    """Seconds since the process started, or None if it cannot be read."""
    if not pid:
        return None
    result = subprocess.run(["/bin/ps", "-p", str(pid), "-o", "etime="],
                            capture_output=True, text=True)
    text = result.stdout.strip()
    if result.returncode != 0 or not text:
        return None
    days, _, clock = text.rpartition("-")
    try:
        parts = [int(part) for part in clock.split(":")]
        seconds = 0
        for part in parts:
            seconds = seconds * 60 + part
        return seconds + int(days or 0) * 86400
    except ValueError:
        return None


def provider_settling(spec, pid):
    """True while an on-demand provider may still be showing its first prompt."""
    if not spec.on_demand or not pid:
        return False
    age = process_age(pid)
    # An unreadable age usually means the provider just exited; never attach blind.
    return age is None or age < ON_DEMAND_SETTLE_SECONDS


def is_traced(pid):
    try:
        flags = subprocess.check_output(["/bin/ps", "-p", str(pid), "-o", "flags="], text=True).strip()
    except subprocess.CalledProcessError:
        return False
    return bool(flags) and bool(int(flags, 16) & 0x800)  # Darwin P_TRACED


def has_library_mapping(vmmap_output, library):
    candidates = {str(library), os.path.realpath(library)}
    for line in vmmap_output.splitlines():
        stripped = line.rstrip()
        if any(stripped.endswith(" " + target) for target in candidates):
            return True
    return False


def menu_bar_agent_pid():
    """Return the current MenuBarAgent PID, or None while it is restarting."""
    try:
        output = subprocess.check_output([LAUNCHCTL, "print", SERVICE], text=True)
    except subprocess.CalledProcessError:
        return None
    match = re.search(r"^\s*pid = (\d+)", output, re.MULTILINE)
    return int(match.group(1)) if match else None


@contextmanager
def temporary_launch_environment(library_path):
    domain = subprocess.check_output(
        [LAUNCHCTL, "print", f"gui/{os.getuid()}"], text=True
    )
    environment = re.search(
        r"^\tenvironment = \{\n(.*?)^\t\}", domain, re.MULTILINE | re.DOTALL
    )
    if environment is None:
        raise RuntimeError("Cannot establish prior launch environment")
    prior = re.search(
        rf"^\t\t{re.escape(ENVIRONMENT_KEY)} => (.*)$",
        environment.group(1), re.MULTILINE,
    )
    old_value = prior.group(1) if prior else None
    library_str = str(library_path)
    if old_value:
        entries = old_value.split(":")
        value = old_value if library_str in entries else f"{old_value}:{library_str}"
    else:
        value = library_str
    try:
        subprocess.run([LAUNCHCTL, "setenv", ENVIRONMENT_KEY, value], check=True)
        yield
    finally:
        restore = (["unsetenv", ENVIRONMENT_KEY] if old_value is None else
                   ["setenv", ENVIRONMENT_KEY, old_value])
        subprocess.run([LAUNCHCTL, *restore], check=True)
        print("Prior launch environment restored", flush=True)


def legacy_main(library_path):
    """Restart through the launch environment. The caller holds loader.lock."""
    previous_pid = menu_bar_agent_pid()
    with temporary_launch_environment(library_path.as_posix()):
        subprocess.run([LAUNCHCTL, "kickstart", "-k", SERVICE], check=True)
    for _ in range(100):
        current_pid = menu_bar_agent_pid()
        if current_pid and current_pid != previous_pid:
            mapped = subprocess.run(
                ["/usr/bin/vmmap", "-w", str(current_pid)],
                capture_output=True, text=True, timeout=20,
            )
            if mapped.returncode == 0 and has_library_mapping(mapped.stdout, library_path):
                print(f"MenuBarAgent started: {current_pid}", flush=True)
                return current_pid
        time.sleep(0.1)
    raise RuntimeError("MenuBarAgent did not report a verified patched PID")


def current_boot_arguments():
    # NVRAM describes the next boot; kern.bootargs describes this process's OS.
    return subprocess.check_output(
        ["/usr/sbin/sysctl", "-n", "kern.bootargs"], text=True
    ).strip()


def amfi_globally_disabled():
    return any(
        token.startswith("amfi_get_out_of_my_way=")
        and token.split("=", 1)[1] in ("1", "0x1")
        for token in current_boot_arguments().split()
    )


def debugger_load(service, library_path, lldb, *, timeout=30):
    """Request a suspended launch, attach briefly, and verify the loaded library."""
    if any(c in str(library_path) for c in "\n\r\0"):
        raise ValueError("Invalid library path")
    launched = False
    try:
        # Like the installed loader, stage the variable only until launchd has
        # spawned the target. Restore it before waiting for debugger attachment.
        # kickstart -s works as the service owner; launchctl debug needs root.
        with temporary_launch_environment(library_path):
            result = subprocess.run(
                [LAUNCHCTL, "kickstart", "-k", "-p", "-s", service], check=True,
                capture_output=True, text=True, timeout=timeout,
            )
            launched = True
        pid = int(result.stdout.strip())
        with tempfile.TemporaryDirectory(prefix="macisland-debugger-") as scratch:
            # Attach to the requested suspended launch and detach to resume it.
            # Startup timing can vary; verify the mapping rather than assume
            # attachment occurred before dyld. No debugger remains running.
            result = subprocess.run(
                [lldb, "--no-lldbinit", "--batch", "--attach-pid", str(pid),
                 "--one-line-before-file",
                 f"settings set symbols.clang-modules-cache-path {scratch}/modules",
                 "--one-line", "process detach"],
                check=True, capture_output=True, text=True, timeout=timeout,
            )
            print(result.stdout, end="", flush=True)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            mapped = subprocess.run(
                ["/usr/bin/vmmap", "-w", str(pid)], capture_output=True,
                text=True, timeout=timeout,
            )
            if mapped.returncode == 0 and has_library_mapping(mapped.stdout, library_path):
                print(f"Verified injected library in PID {pid}", flush=True)
                return pid
            time.sleep(0.2)
        raise RuntimeError("Process started but injected library was not verified")
    except BaseException:
        if launched:
            # No persistent launch overrides exist. Restart normally if attach
            # or loading failed, rather than leave a suspended system service.
            subprocess.run(
                [LAUNCHCTL, "kill", "SIGKILL", service],
                capture_output=True, timeout=timeout,
            )
            subprocess.run(
                [LAUNCHCTL, "kickstart", service],
                capture_output=True, timeout=timeout,
            )
        raise


def provider_pid(executable):
    result = subprocess.run(
        ["/usr/bin/pgrep", "-u", str(os.getuid()), "-x", Path(executable).name],
        capture_output=True, text=True,
    )
    if result.returncode == 1:
        return None
    result.check_returncode()
    candidates = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if not candidates or not all(pid.isdecimal() for pid in candidates):
        raise RuntimeError(f"Could not identify the current user's {Path(executable).name} provider")
    verified = []
    for pid in candidates:
        ps = subprocess.run(["/bin/ps", "-p", pid, "-o", "comm="], capture_output=True, text=True)
        if ps.returncode != 0:
            # On-demand providers can exit between pgrep and ps inspection.
            continue
        if ps.stdout.strip() == executable:
            verified.append(pid)
    if not verified:
        return None
    if len(verified) > 1:
        raise RuntimeError(f"Multiple {Path(executable).name} instances are active: {', '.join(verified)}")
    return verified[0]


def music_pid():
    return provider_pid(MUSIC_EXE)


def clock_pid():
    return provider_pid(CLOCK_EXE)


def spotlight_pid():
    return provider_pid(SPOTLIGHT_EXE)


def banner_pid():
    return provider_pid(CONTROLCENTER_EXE)


def airdrop_pid():
    return provider_pid(AIRDROP_EXE)


def facetime_pid():
    return provider_pid(FACETIME_EXE)


def provider_pid_getter(spec):
    return globals()[spec.pid_getter_name]


def provider_library(base_library, spec):
    return Path(base_library).with_name(spec.library_name)


def provider_container_library(spec):
    if not spec.container_bundle:
        return None
    return (
        Path.home()
        / "Library/Containers"
        / spec.container_bundle
        / "Data/Library/MacIsland"
        / spec.library_name
    )


def stage_provider_library(spec, library):
    """Mirror a trusted provider dylib into a sandboxed app's container if needed."""
    target = provider_container_library(spec)
    if target is None:
        return library
    container_lib_dir = target.parent.parent
    info = container_lib_dir.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise RuntimeError(f"Unexpected sandbox container directory: {container_lib_dir}")
    target_dir = target.parent
    if target_dir.exists() or target_dir.is_symlink():
        dir_info = target_dir.lstat()
        if not stat.S_ISDIR(dir_info.st_mode) or dir_info.st_uid != os.getuid() or dir_info.st_mode & 0o022:
            raise RuntimeError(f"Untrusted container library directory: {target_dir}")
    else:
        target_dir.mkdir(mode=0o700)
        target_dir.chmod(0o700)
    source_bytes = library.read_bytes()
    needs_write = True
    if target.exists() and not target.is_symlink():
        t_info = target.lstat()
        if (
            stat.S_ISREG(t_info.st_mode)
            and t_info.st_uid == os.getuid()
            and not (t_info.st_mode & 0o022)
            and t_info.st_size == len(source_bytes)
            and target.read_bytes() == source_bytes
        ):
            needs_write = False
    if needs_write:
        staged = target.with_name(target.name + ".next")
        staged.unlink(missing_ok=True)
        try:
            fd = os.open(str(staged), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o755)
            try:
                os.write(fd, source_bytes)
            finally:
                os.close(fd)
            staged.chmod(0o755)
            staged.replace(target)
        finally:
            staged.unlink(missing_ok=True)
    require_trusted_library(target)
    return target


def available_provider_pid(pid, get_pid):
    if get_pid() != pid:
        raise RuntimeError("The UI provider restarted")
    if is_traced(pid):
        raise RuntimeError("The UI provider is already being debugged")


def stop_managed_provider(library, get_pid, extra_libraries=()):
    """Unmap our old provider code before replacing it or restoring a backup."""
    pid = get_pid()
    if pid is None:
        return False
    try:
        mapped = subprocess.check_output(["/usr/bin/vmmap", "-w", pid], text=True, timeout=20)
    except subprocess.CalledProcessError:
        if get_pid() != pid:
            return False
        raise
    candidates = [library, *(lib for lib in extra_libraries if lib is not None)]
    if not any(has_library_mapping(mapped, candidate) for candidate in candidates):
        return False
    available_provider_pid(pid, get_pid)
    try:
        os.kill(int(pid), 15)
    except ProcessLookupError:
        return True
    for _ in range(50):
        if get_pid() != pid:
            return True
        time.sleep(0.1)
    raise RuntimeError("The old UI provider is still running")


def stop_all_providers(library):
    stopped = []
    for spec in PROVIDERS:
        container_lib = provider_container_library(spec)
        extras = (container_lib,) if container_lib is not None else ()
        if stop_managed_provider(provider_library(library, spec), provider_pid_getter(spec), extra_libraries=extras):
            stopped.append(spec.name)
            if spec.restart_on_stop:
                subprocess.run(["/usr/bin/open", "-gj", "-b", spec.bundle],
                               check=False, timeout=15)
    return stopped


def prepare_provider(spec, library, lldb, *, launch):
    """Install an optional native layout and verify its witness hook."""
    name, bundle, get_pid = spec.name, spec.bundle, provider_pid_getter(spec)
    if not library.is_file():
        return None
    require_supported_build()
    require_trusted_library(library)
    pid = get_pid()
    if pid is None and launch:
        subprocess.run(["/usr/bin/open", "-gj", "-b", bundle],
                       check=True, timeout=15)
        for _ in range(50):
            pid = get_pid()
            if pid:
                break
            time.sleep(0.1)
        if pid is None:
            raise RuntimeError(f"The native {name} UI provider did not start")
    if pid is None:
        return None
    if not lldb:
        raise RuntimeError(f"LLDB is required for the native {name} layout")

    load_library = stage_provider_library(spec, library)
    allow_unverified = allow_unverified_build()
    # Encode the filesystem bytes, including spaces and quotes, as a C literal.
    path = '"' + ''.join(f'\\x{byte:02x}' for byte in os.fsencode(load_library)) + '"'
    # Numeric Darwin dlopen flags (RTLD_NOW=0x2, RTLD_LOCAL=0x4, RTLD_NOLOAD=0x10)
    # with explicit LLDB call-result casts avoid compiling @import Darwin against
    # a cold Clang module cache and stay valid inside LLDB's wrapper function body.
    with tempfile.TemporaryDirectory(prefix=f"macisland-{name}-") as scratch:
        def invoke(symbol, load):
            available_provider_pid(pid, get_pid)
            expr = f'void *h = (void *)dlopen({path}, 0x12); bool resident = h != 0; '
            if load:
                expr += f'if (!h) h = (void *)dlopen({path}, 0x6); '
                if allow_unverified:
                    expr += (
                        'void (*allow_fn)(int) = h ? (void(*)(int))(void *)dlsym(h, "mi_set_allow_unverified_build") : 0; '
                        'if (allow_fn) allow_fn(1); '
                    )
            expr += (f'int (*fn)(void) = h ? (int(*)(void))(void *)dlsym(h, "{symbol}") : 0; '
                     'int rc = !h ? -101 : (fn ? fn() : -100); if (resident) (int)dlclose(h); (int)rc')
            try:
                result = subprocess.run(
                    [lldb, "--no-lldbinit", "--batch", "--attach-pid", pid,
                     "-O", f"settings set symbols.clang-modules-cache-path {scratch}/modules",
                     "-o", f"expr -a true -t {PROVIDER_EXPR_TIMEOUT_US} -l objc++ -- " + expr,
                     "-o", "process detach"], capture_output=True, text=True,
                    timeout=PROVIDER_LLDB_TIMEOUT,
                )
            except subprocess.TimeoutExpired as error:
                raise TaintedProviderError(
                    f"LLDB did not finish {symbol} in the {name} UI provider within "
                    f"{PROVIDER_LLDB_TIMEOUT} s") from error
            match = re.search(r"^\(int\) \$\d+ = (-?\d+)$", result.stdout, re.MULTILINE)
            if result.returncode or not match:
                err_text = result.stderr.strip()
                if not err_text:
                    err_lines = [line.strip() for line in result.stdout.splitlines() if "error:" in line]
                    err_text = "; ".join(err_lines) if err_lines else (
                        result.stdout.strip().splitlines()[-1] if result.stdout.strip() else ""
                    )
                raise RuntimeError(f"Could not verify {symbol} in the {name} UI provider: {err_text}")
            return int(match.group(1))

        enable_symbol = f"mi_{name}_enable"
        rc = invoke(enable_symbol, True)
        if rc == -101:
            raise RuntimeError(f"Could not load {library.name} into the {name} UI provider")
        if rc == -100:
            raise RuntimeError(
                f"Symbol {enable_symbol} is missing in the {name} UI provider "
                "(an older library may still be mapped)")
        if rc != 0:
            raise RuntimeError(f"The {name} UI provider rejected the build or bundle")
        # Installation runs on the target's main queue after LLDB detaches.
        # At login that queue can be busy; 0 means it has not run yet.
        state = 0
        for delay in PROVIDER_READY_DELAYS:
            time.sleep(delay)
            state = invoke(f"mi_{name}_status", False)
            if state == 1:
                print(f"Verified native {name} layout in PID {pid}", flush=True)
                return pid
            if state < 0:
                break
        raise RuntimeError(f"The {name} provider did not accept its native layout (state {state})")


def restart_tainted_provider(spec, pid):
    """Replace a provider whose thread state LLDB may have left inconsistent.

    Nothing about such a process can be trusted (ControlCenter kept running
    with a second NSApplicationMain on its main thread and dropped its hot-key
    handlers), so it is killed outright and relaunched clean.
    """
    get_pid = provider_pid_getter(spec)
    if not pid or get_pid() != pid:
        return False
    try:
        os.kill(int(pid), signal.SIGKILL)
    except ProcessLookupError:
        return False
    for _ in range(50):
        if get_pid() != pid:
            break
        time.sleep(0.1)
    if spec.restart_on_stop:
        subprocess.run(["/usr/bin/open", "-gj", "-b", spec.bundle], check=False, timeout=15)
    return True


def prepare_spec_safely(spec, library, lldb, *, launch):
    """Optional provider layouts must never prevent the island from loading."""
    try:
        return prepare_provider(spec, library, lldb, launch=launch)
    except TaintedProviderError as error:
        pid = provider_pid_getter(spec)()
        restarted = restart_tainted_provider(spec, pid)
        log(f"Native {spec.name} setup aborted: {error}; "
            + ("restarted the provider so it runs unmodified" if restarted else "provider already exited"),
            error=True)
        return None
    except Exception as error:
        log(f"Native {spec.name} setup skipped: {error}", error=True)
        return None


def inject(state, *, force_debugger=False, only_unpatched_providers=False, launch_music=True,
           skip_providers=False):
    """Apply the island (required), then the provider layouts (optional).

    The caller holds loader.lock. Records what was patched in ``state``.
    """
    require_supported_build()
    library_path = Path(LIBRARY)
    if not library_path.is_file():
        raise RuntimeError("Missing island.dylib; service unchanged")
    require_trusted_library(library_path)
    legacy = amfi_globally_disabled() and not force_debugger
    lldb = find_lldb(required=not legacy)
    if not legacy:
        if not sip_allows_debugging():
            raise RuntimeError(
                "This loader requires SIP debugging disabled "
                "(csrutil enable --without debug or csrutil disable)"
            )
    pid = menu_bar_agent_pid()
    if pid and is_traced(pid):
        raise RuntimeError("MenuBarAgent is being debugged; leave it unchanged")

    # Restore the island first. At login every provider attach competes with
    # the rest of the session for CPU, and a slow or failing optional provider
    # must not hold back the notch itself.
    if legacy:
        new_pid = legacy_main(library_path)
    else:
        new_pid = debugger_load(SERVICE, library_path.resolve(), lldb)
    state["menubar"] = process_identity(new_pid)

    if skip_providers:
        return new_pid
    for spec in PROVIDERS:
        spec_lib = provider_library(library_path, spec)
        get_pid = provider_pid_getter(spec)
        current_id = process_identity(get_pid()) if only_unpatched_providers else None
        if only_unpatched_providers and current_id and current_id == state.get(spec.name):
            state[spec.name] = current_id
        elif spec.on_demand and provider_settling(spec, get_pid()):
            # Left unrecorded, so the watcher patches it once it is idle.
            state.pop(spec.name, None)
        else:
            launch = launch_music if spec.launch_on_install else False
            patched = prepare_spec_safely(spec, spec_lib, lldb, launch=launch)
            state[spec.name] = process_identity(patched)
    return new_pid


def prune_expired_attempts(state, name, now=None):
    now = time.time() if now is None else now
    key = f"{name}_attempts"
    recent = [t for t in state.get(key, []) if isinstance(t, (int, float)) and 0 <= now - t < REAPPLY_WINDOW]
    if recent:
        state[key] = recent
    else:
        state.pop(key, None)
    if len(recent) < REAPPLY_LIMIT:
        state.pop(f"{name}_paused", None)
    return recent


def take_attempt(state, name, now=None):
    """Allow at most REAPPLY_LIMIT automatic attempts per REAPPLY_WINDOW."""
    now = time.time() if now is None else now
    recent = prune_expired_attempts(state, name, now=now)
    if len(recent) >= REAPPLY_LIMIT:
        if not state.get(f"{name}_paused"):
            log(f"{name}: {REAPPLY_LIMIT} automatic attempts within {REAPPLY_WINDOW // 60} minutes; "
                "pausing to avoid a restart loop", error=True)
            state[f"{name}_paused"] = True
        return False
    recent.append(now)
    state[f"{name}_attempts"] = recent
    return True


def ensure(*, wait=False):
    """Periodic check: reapply only to service instances not yet patched."""
    library_path = Path(LIBRARY)
    if not library_path.is_file():
        return
    with (library_path.parent / "loader.lock").open("a") as lock:
        flags = fcntl.LOCK_EX if wait else (fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            fcntl.flock(lock, flags)
        except BlockingIOError:
            return  # An install, removal or another loader is running.
        state = load_state()
        before = json.dumps(state, sort_keys=True)
        try:
            ensure_locked(library_path, state)
        finally:
            if json.dumps(state, sort_keys=True) != before:
                save_state(state)


def ensure_locked(library_path, state):
    build = current_build()
    if not is_supported_build(build):
        if not allow_unverified_build():
            if state.get("unsupported_build") != build:
                log(f"Unsupported OS build {build}; automatic patching paused", error=True)
                state["unsupported_build"] = build
            return
        state.pop("unsupported_build", None)
        if state.get("unverified_build") != build:
            log(f"OS build {build} is unverified; continuing because {ALLOW_UNVERIFIED_ENV} is enabled",
                error=True)
            state["unverified_build"] = build
    else:
        state.pop("unsupported_build", None)
        state.pop("unverified_build", None)

    now = time.time()
    for component in MANAGED_COMPONENTS:
        prune_expired_attempts(state, component, now=now)
    # The island itself never waits: it is a short attach without injected
    # code. Provider attaches run code in the target and wait for a quiet
    # system instead of spending their attempts on timeouts.
    overloaded = system_overloaded()
    if overloaded:
        if not state.get("load_deferred"):
            log("System is under heavy load; deferring UI provider patches until it settles")
            state["load_deferred"] = True
    else:
        state.pop("load_deferred", None)
    menubar = process_identity(menu_bar_agent_pid())
    if menubar and menubar != state.get("menubar"):
        if take_attempt(state, "menubar", now=now):
            log(f"MenuBarAgent {menubar} is not patched; applying")
            try:
                if overloaded:
                    inject(state, only_unpatched_providers=True, launch_music=False, skip_providers=True)
                else:
                    inject(state, only_unpatched_providers=True, launch_music=False)
            except Exception as error:
                log(f"MenuBarAgent patch failed: {error}", error=True)
        return
    if overloaded:
        return
    for spec in PROVIDERS:
        spec_lib = provider_library(library_path, spec)
        if not spec_lib.is_file():
            continue
        try:
            provider = provider_pid_getter(spec)()
            identity = process_identity(provider)
        except Exception:
            continue
        # Optional providers start on demand; do not launch them here.
        if not identity or identity == state.get(spec.name):
            continue
        if provider_settling(spec, provider):
            if state.get(f"{spec.name}_settling") != identity:
                log(f"{spec.name.capitalize()} UI provider {identity} just started for a user prompt; "
                    f"patching it after {ON_DEMAND_SETTLE_SECONDS} s")
                state[f"{spec.name}_settling"] = identity
            continue
        state.pop(f"{spec.name}_settling", None)
        if not take_attempt(state, spec.name, now=now):
            continue
        log(f"{spec.name.capitalize()} UI provider {identity} is not patched; applying")
        lldb = find_lldb(required=False)
        pid = prepare_spec_safely(spec, spec_lib, lldb, launch=False)
        state[spec.name] = process_identity(pid)


def print_status(force_debugger):
    state = load_state()
    now = time.time()
    build = current_build()
    globally_disabled = amfi_globally_disabled()
    if is_supported_build(build):
        build_status = "supported"
    else:
        build_status = format_unverified_status()
    print(f"OS build: {build} ({build_status})")
    print(f"AMFI-disable boot flag active: {globally_disabled}")
    print(f"Selected loader: {'legacy' if globally_disabled and not force_debugger else 'debugger'}")
    print(f"Debugger: {find_lldb(required=False) or 'not found'}")
    menubar = process_identity(menu_bar_agent_pid())
    print(f"MenuBarAgent: {menubar or 'not running'}; matches last recorded instance: "
          f"{bool(menubar) and menubar == state.get('menubar')}")
    for spec in PROVIDERS:
        try:
            identity = process_identity(provider_pid_getter(spec)())
        except Exception:
            identity = None
        print(f"{spec.name.capitalize()} UI provider: {identity or 'not running'}; matches last recorded instance: "
              f"{bool(identity) and identity == state.get(spec.name)}")
    for name in MANAGED_COMPONENTS:
        recent = [t for t in state.get(f"{name}_attempts", [])
                  if isinstance(t, (int, float)) and 0 <= now - t < REAPPLY_WINDOW]
        if state.get(f"{name}_paused") and len(recent) >= REAPPLY_LIMIT:
            print(f"Automatic {name} reapplication paused after repeated attempts")


def parse_connected_provider(line):
    # type: (str) -> Optional[str]
    for token, name in PROVIDER_LOG_TOKENS:
        if token in line:
            return name
    return None


def watch(*, fallback_interval=WATCH_FALLBACK_INTERVAL, debounce=WATCH_DEBOUNCE, max_cycles=None):
    stop_requested = False
    previous_handlers = {}

    def handle_signal(signum, _frame):
        nonlocal stop_requested
        stop_requested = True

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            previous_handlers[sig] = signal.signal(sig, handle_signal)
        except ValueError:
            pass

    def start_stream():
        try:
            return subprocess.Popen(
                ["/usr/bin/log", "stream", "--style", "compact", "--predicate", WATCH_LOG_PREDICATE],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, bufsize=1,
            )
        except OSError:
            return None

    stream = None
    try:
        ensure(wait=True)
        stream = start_stream()
        cycles = 0
        while not stop_requested and (max_cycles is None or cycles < max_cycles):
            cycles += 1
            if stream is None or stream.stdout is None:
                time.sleep(fallback_interval)
                ensure()
                if not stop_requested:
                    stream = start_stream()
                continue
            ready, _, _ = select.select([stream.stdout], [], [], fallback_interval)
            if stop_requested:
                break
            if not ready:
                ensure()
                continue
            line = stream.stdout.readline()
            if not line:
                try:
                    stream.terminate()
                    stream.wait(timeout=2)
                except (OSError, subprocess.SubprocessError):
                    pass
                stream = None
                time.sleep(min(1.0, fallback_interval))
                ensure()
                if not stop_requested:
                    stream = start_stream()
                continue
            matched = parse_connected_provider(line) is not None
            deadline = time.monotonic() + debounce
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                more, _, _ = select.select([stream.stdout], [], [], remaining)
                if not more:
                    break
                extra = stream.stdout.readline()
                if not extra:
                    break
                if parse_connected_provider(extra) is not None:
                    matched = True
            if matched:
                ensure()
    finally:
        if stream is not None:
            try:
                stream.terminate()
                stream.wait(timeout=5)
            except (OSError, subprocess.SubprocessError):
                try:
                    stream.kill()
                except OSError:
                    pass
        for sig, handler in previous_handlers.items():
            try:
                signal.signal(sig, handler)
            except ValueError:
                pass


def scene_audit_dir():
    return Path.home() / "Library/Containers/com.apple.MenuBarAgent/Data/Library/MacIsland"


def set_scene_audit_enabled(enabled, audit_dir=None):
    target_dir = scene_audit_dir() if audit_dir is None else Path(audit_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    flag = target_dir / AUDIT_FLAG_NAME
    if enabled:
        fd = os.open(str(flag), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        os.close(fd)
    else:
        flag.unlink(missing_ok=True)
    return flag


def clear_scene_audit(audit_dir=None):
    target_dir = scene_audit_dir() if audit_dir is None else Path(audit_dir)
    log_path = target_dir / AUDIT_LOG_NAME
    log_path.unlink(missing_ok=True)
    return log_path


def _audit_float(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


def _audit_classify_role(record):
    if record.get("family") == "hosted":
        return "hosted_banner"
    obs_loc = record.get("obstructionLocation")
    native = record.get("native") or {}
    n_margins = native.get("margins") or {}
    n_max = native.get("max") or {}
    max_h = _audit_float(n_max.get("h"))
    max_w = _audit_float(n_max.get("w"))
    lead = _audit_float(n_margins.get("leading"))
    trail = _audit_float(n_margins.get("trailing"))
    if isinstance(obs_loc, dict) and "noObstruction" in obs_loc and max_h is not None and max_h <= 42:
        if max_w is not None and max_w <= 60:
            return "minimal_detached"
    if max_h is not None and max_h <= 42:
        if lead is not None and trail is not None:
            if lead > 0 and trail == 0:
                return "compact_leading"
            if lead == 0 and trail > 0:
                return "compact_trailing"
        if max_w is not None and max_w <= 60:
            return "minimal_detached"
        return "compact_wing"
    return "expanded_platter"


def _analyze_audit_record(record):
    notch = record.get("notch") or {}
    native = record.get("native") or {}
    patched = record.get("patched") or {}
    policy = record.get("policy") or {}
    viewport = record.get("viewport") or {}

    role = _audit_classify_role(record)
    obs_loc = record.get("obstructionLocation")
    has_no_obstruction = isinstance(obs_loc, dict) and "noObstruction" in obs_loc

    notch_w = _audit_float(notch.get("w"))
    notch_h = _audit_float(notch.get("h"))
    vp_w = _audit_float(viewport.get("w"))
    p_min = patched.get("min") or {}
    p_margins = patched.get("margins") or {}
    canon_obs = patched.get("canonicalObstructionRect") or {}
    pub_obs = patched.get("publishedObstructionRect") or {}

    is_airdrop = any(
        record.get(field) is not None and "airdrop" in str(record.get(field)).lower()
        for field in ("client", "elementKind", "persistenceId", "persistence")
    )

    min_w = _audit_float(p_min.get("w"))
    proposal_w = vp_w if (vp_w and vp_w > 0) else min_w
    obs_w = _audit_float(canon_obs.get("w")) or (notch_w + 2.0 if notch_w else None)
    pub_obs_h = _audit_float(pub_obs.get("h"))
    lead = _audit_float(p_margins.get("leading")) or 0.0
    trail = _audit_float(p_margins.get("trailing")) or 0.0
    top = _audit_float(p_margins.get("top")) or 0.0
    short_h = _audit_float(policy.get("shortHeight")) or 0.0
    extends_below = bool(policy.get("extendsBelow"))
    intersects = bool(policy.get("intersects"))

    usable_wing = None
    if proposal_w is not None and obs_w is not None and proposal_w >= obs_w:
        usable_wing = round((proposal_w - obs_w) / 2.0 - max(lead, trail) - DEFAULT_NOTCH_CLEARANCE, 2)

    min_usable_wing = None
    if min_w is not None and obs_w is not None and min_w >= obs_w:
        min_usable_wing = round((min_w - obs_w) / 2.0 - max(lead, trail) - DEFAULT_NOTCH_CLEARANCE, 2)

    p_act = patched.get("activityMetrics")
    activity_usable_wing = None
    if isinstance(p_act, dict):
        act_max_w = _audit_float(p_act.get("expandedMaxWidth"))
        act_scale = _audit_float(p_act.get("expandedScale")) or 1.0
        act_obs = p_act.get("obstructionSize") or {}
        act_obs_w = _audit_float(act_obs.get("w"))
        if act_max_w is not None and act_obs_w is not None and act_max_w >= act_obs_w:
            activity_usable_wing = round(((act_max_w - act_obs_w) / 2.0 - 20.0) * act_scale, 2)

    flags = []
    family = record.get("family")
    mode = record.get("layoutMode")
    if role == "minimal_detached" and has_no_obstruction and patched.get("applied"):
        flags.append("DETACHED_NO_OBSTRUCTION_PATCHED")
    if role in ("compact_leading", "compact_trailing") and native.get("obstructionSpace") is None and intersects:
        flags.append("COMPACT_TRANSITION_MARGIN_JITTER")
    if short_h > 0:
        flags.append("DROPPED_BELOW_NOTCH")
    if intersects and extends_below and short_h == 0 and notch_h is not None and top < notch_h:
        flags.append("TOP_MARGIN_COLLISION")
    if (
        family == "elementView"
        and role == "expanded_platter"
        and (mode == "expanded" or extends_below)
        and short_h == 0
        and activity_usable_wing is not None
        and activity_usable_wing < TARGET_EXPANDED_WING_CONTENT
    ):
        flags.append("ACTIVITY_METRICS_STARVED")
    if (
        is_airdrop
        and family == "elementView"
        and role == "expanded_platter"
        and (mode == "expanded" or extends_below)
        and short_h == 0
    ):
        airdrop_floor = max(AIRDROP_CARD_WIDTH, (notch_w or 0.0) + AIRDROP_SHOULDER_SPAN)
        if min_w is not None and min_w > airdrop_floor + 16.0:
            flags.append("AIRDROP_DEAD_WINGS")
        if notch_h is not None and (pub_obs_h is None or pub_obs_h < notch_h + AIRDROP_OBSTRUCTION_CLEARANCE):
            flags.append("AIRDROP_NOTCH_CLIP")
    if (
        not is_airdrop
        and family == "elementView"
        and role == "expanded_platter"
        and (mode == "expanded" or extends_below)
        and short_h == 0
        and min_usable_wing is not None
        and min_usable_wing < TARGET_EXPANDED_WING_CONTENT
    ):
        flags.append("MIN_WING_STARVED")
    if (
        not is_airdrop
        and family == "elementView"
        and role == "expanded_platter"
        and mode in (None, "expanded")
        and extends_below
        and short_h == 0
        and usable_wing is not None
        and usable_wing < TARGET_EXPANDED_WING_CONTENT
    ):
        flags.append("VIEWPORT_WING_STARVED")
    if not flags:
        flags.append("OK")

    return {
        "client": record.get("client"),
        "elementKind": record.get("elementKind"),
        "role": role,
        "layoutMode": mode,
        "family": family,
        "minUsableWing": min_usable_wing,
        "viewportUsableWing": usable_wing,
        "activityUsableWing": activity_usable_wing,
        "flags": flags,
    }


def summarize_scene_audit(audit_dir=None):
    # type: (Optional[Path]) -> Dict[str, Any]
    target_dir = scene_audit_dir() if audit_dir is None else Path(audit_dir)
    flag_path = target_dir / AUDIT_FLAG_NAME
    log_path = target_dir / AUDIT_LOG_NAME
    enabled = flag_path.is_file()
    log_exists = log_path.is_file()
    if not log_exists:
        return {
            "enabled": enabled,
            "log_exists": False,
            "log_path": str(log_path),
            "total_records": 0,
            "scene_group_count": 0,
            "clients_seen": [],
            "flagged_scenes": [],
            "short_host_events": 0,
        }
    grouped = {}
    jitter_roles = set()
    clients = set()
    short_events = 0
    total = 0
    try:
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        lines = []
    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        total += 1
        event = rec.get("event")
        if event == "scene_settings":
            analyzed = _analyze_audit_record(rec)
            client = rec.get("client")
            if isinstance(client, str) and client:
                clients.add(client)
            key = json.dumps(
                [client, rec.get("elementKind"), analyzed["role"], rec.get("layoutMode"), rec.get("family")],
                sort_keys=True,
            )
            if "COMPACT_TRANSITION_MARGIN_JITTER" in analyzed["flags"]:
                jitter_roles.add(key)
            if key in jitter_roles and "COMPACT_TRANSITION_MARGIN_JITTER" not in analyzed["flags"]:
                analyzed["flags"] = [f for f in analyzed["flags"] if f != "OK"] + ["COMPACT_TRANSITION_MARGIN_JITTER"]
            grouped[key] = analyzed
        elif event == "short_host":
            short_events += 1
    flagged = [entry for entry in grouped.values() if entry["flags"] != ["OK"]]
    return {
        "enabled": enabled,
        "log_exists": True,
        "log_path": str(log_path),
        "total_records": total,
        "scene_group_count": len(grouped),
        "clients_seen": sorted(clients),
        "flagged_scenes": flagged,
        "short_host_events": short_events,
    }


def doctor_report(*, force_debugger=False, probe_lldb=True):
    # type: (bool, bool) -> Dict[str, Any]
    state = load_state()
    now = time.time()
    build = current_build()
    unverified_source = unverified_build_source()
    sip = parse_sip_status()
    globally_disabled = amfi_globally_disabled()
    debug_access = check_debug_access() if sys.platform == "darwin" else {
        "dev_tools_enabled": False,
        "developer_group": False,
        "ready": False,
        "dev_tools_status": "",
    }
    lldb = find_lldb(required=False)
    lldb_probe = None
    if probe_lldb and lldb and sip["allows_debugging"]:
        ok, detail = probe_lldb_attach(lldb)
        lldb_probe = {"ok": ok, "detail": detail}
    arch_info = detect_executable_arch()
    installed_arches = installed_library_arches(arch_info.get("arch"))
    displays = detect_displays()
    menubar = process_identity(menu_bar_agent_pid())
    providers = {}
    for spec in PROVIDERS:
        try:
            identity = process_identity(provider_pid_getter(spec)())
        except Exception:
            identity = None
        providers[spec.name] = {
            "identity": identity,
            "matches_last_recorded": bool(identity) and identity == state.get(spec.name),
        }
    paused = []
    for name in MANAGED_COMPONENTS:
        recent = [t for t in state.get(f"{name}_attempts", [])
                  if isinstance(t, (int, float)) and 0 <= now - t < REAPPLY_WINDOW]
        if state.get(f"{name}_paused") and len(recent) >= REAPPLY_LIMIT:
            paused.append(name)
    scene_audit = summarize_scene_audit()
    return {
        "os_build": build,
        "build_supported": is_supported_build(build),
        "allow_unverified_build": unverified_source is not None,
        "allow_unverified_source": unverified_source,
        "architecture": {
            "menubar_selected": arch_info,
            "installed_libraries": installed_arches,
        },
        "sip": sip,
        "amfi_globally_disabled": globally_disabled,
        "selected_loader": "legacy" if globally_disabled and not force_debugger else "debugger",
        "debugger": lldb,
        "debug_access": debug_access,
        "lldb_probe": lldb_probe,
        "displays": displays,
        "menubar": {
            "identity": menubar,
            "matches_last_recorded": bool(menubar) and menubar == state.get("menubar"),
        },
        "providers": providers,
        "paused_components": paused,
        "scene_audit": scene_audit,
    }


def print_doctor(*, force_debugger=False, as_json=False, probe_lldb=True):
    report = doctor_report(force_debugger=force_debugger, probe_lldb=probe_lldb)
    if as_json:
        print(json.dumps(report, indent=2, sort_keys=True), flush=True)
        return
    if report["build_supported"]:
        build_note = "supported"
    else:
        build_note = format_unverified_status(report.get("allow_unverified_source"))
    sip = report["sip"]
    access = report["debug_access"]
    arch = report["architecture"]["menubar_selected"]
    libs = report["architecture"]["installed_libraries"]
    print(f"OS build: {report['os_build']} ({build_note})")
    slices_note = ", ".join(arch.get("available_slices") or []) or "unknown"
    print(f"Executable slice: {arch['arch']} (available: {slices_note}; via {arch['source']})")
    if libs.get("mismatch"):
        print(
            f"Warning: installed libraries ({libs['island']} / {libs['provider']}) "
            f"do not match {arch['arch']}; reinstall MacIsland Notch to rebuild.",
            file=sys.stderr,
        )
    print(
        f"SIP mode: {sip['mode']} (allows_debugging={sip['allows_debugging']}, "
        f"filesystem_protected={sip['filesystem_protected']})"
    )
    print(
        f"Debug access: DevToolsSecurity={access['dev_tools_enabled']}, "
        f"_developer={access['developer_group']}"
    )
    print(f"Debugger: {report['debugger'] or 'not found'}")
    if report["lldb_probe"] is not None:
        probe = report["lldb_probe"]
        print(f"LLDB attach probe: {'ok' if probe['ok'] else 'failed (' + probe['detail'] + ')'}")
    else:
        print("LLDB attach probe: skipped (debugging restricted or lldb unavailable)")
    for d in report["displays"]:
        notch = f"{d['notch'][0]:g}x{d['notch'][1]:g}pt" if d.get("notch") else "none"
        kind = "built-in" if d.get("builtin") else "external"
        print(
            f"Display {d['id']} ({kind}): {d['width']:g}x{d['height']:g}@{d['scale']:g}x, notch={notch}"
        )
    mb = report["menubar"]
    print(
        f"MenuBarAgent: {mb['identity'] or 'not running'}; "
        f"matches last recorded instance: {mb['matches_last_recorded']}"
    )
    for spec in PROVIDERS:
        info = report["providers"][spec.name]
        print(
            f"{spec.name.capitalize()} UI provider: {info['identity'] or 'not running'}; "
            f"matches last recorded instance: {info['matches_last_recorded']}"
        )
    for name in report["paused_components"]:
        print(f"Automatic {name} reapplication paused after repeated attempts")
    audit = report["scene_audit"]
    if not audit["enabled"] and not audit["log_exists"]:
        print("Scene audit: disabled (enable with `--audit enable` to detect unhandled clients)")
    else:
        state_word = "enabled" if audit["enabled"] else "disabled"
        print(
            f"Scene audit: {state_word}; records={audit['total_records']}, "
            f"clients={len(audit['clients_seen'])}, flagged={len(audit['flagged_scenes'])}"
        )
        for item in audit["flagged_scenes"]:
            client = item.get("client") or "unknown"
            role = item.get("role") or "unknown"
            flags = ", ".join(item.get("flags") or [])
            wing = item.get("viewportUsableWing")
            if wing is None:
                wing = item.get("minUsableWing")
            wing_note = f" (usable_wing={wing}pt)" if wing is not None else ""
            print(f"  Flagged scene: {client} [{role}] -> {flags}{wing_note}")


def _debug_access_remediation_cmds(access):
    cmds = []
    if not access["dev_tools_enabled"]:
        cmds.append("sudo DevToolsSecurity -enable")
    if not access["developer_group"]:
        cmds.append('sudo dseditgroup -o edit -a "$USER" -t user _developer')
    return cmds


def check_install_env():
    sip = parse_sip_status()
    if not sip["allows_debugging"]:
        print(
            "SIP debugging restriction must be disabled before installing "
            "(recommended in Recovery: `csrutil enable --without debug`, or `csrutil disable`). "
            "No protection settings were changed.",
            file=sys.stderr,
        )
        raise SystemExit(1)
    try:
        lldb = find_lldb(required=True)
    except RuntimeError as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(1)
    access = check_debug_access()
    if sip["mode"] == "partial_debug" and not access["ready"]:
        cmds = _debug_access_remediation_cmds(access)
        print(
            "Partial SIP requires password-free debugging for LLDB attach. Run:\n  "
            + "\n  ".join(cmds),
            file=sys.stderr,
        )
        raise SystemExit(1)
    ok, detail = probe_lldb_attach(lldb)
    if not ok:
        message = f"LLDB preflight attach probe failed: {detail}"
        if not access["ready"]:
            cmds = _debug_access_remediation_cmds(access)
            message += (
                "\nIf LLDB attach is blocked by developer debugging permissions, run:\n  "
                + "\n  ".join(cmds)
            )
        print(message, file=sys.stderr)
        raise SystemExit(1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--status", action="store_true")
    group.add_argument("--doctor", action="store_true",
                       help="Run read-only diagnostics for OS build, slice, SIP, LLDB, displays, providers, and scene audit")
    group.add_argument("--audit", choices=("enable", "disable", "clear", "status"),
                       help="Control or inspect MenuBarAgent live scene-audit telemetry")
    group.add_argument("--detect-arch", action="store_true",
                       help="Print the arm64e architecture slice macOS selects for MenuBarAgent (arm64e or arm64e.x1)")
    group.add_argument("--check-install-env", action="store_true",
                       help="Verify SIP debugging, developer rights, and LLDB attach capability before installing")
    group.add_argument("--watch", action="store_true",
                       help="Watch FrontBoard provider connections and reapply immediately")
    group.add_argument("--ensure", action="store_true",
                       help="Reapply only when MenuBarAgent or a patched UI provider has restarted")
    group.add_argument("--music-only", "--providers-only", dest="music_only", action="store_true",
                       help="Reapply native provider layouts without restarting MenuBarAgent")
    group.add_argument("--stop-music", "--stop-providers", dest="stop_music", action="store_true",
                       help="Detach the installed native provider layouts")
    group.add_argument("--check-build", action="store_true",
                       help="Verify the current OS build is supported or explicitly allowed")
    group.add_argument("--emit-builds-header", action="store_true",
                       help="Print a C preprocessor header defining MACISLAND_SUPPORTED_BUILDS_LIST")
    parser.add_argument("--wait", action="store_true",
                        help="Wait for loader.lock when used with --ensure")
    parser.add_argument("--debugger", action="store_true",
                        help="Force the process-scoped debugger loader")
    parser.add_argument("--json", action="store_true",
                        help="Emit machine-readable JSON output where supported")
    args = parser.parse_args()
    if args.emit_builds_header:
        sys.stdout.write(format_supported_builds_header())
        return
    if args.detect_arch:
        info = detect_executable_arch()
        if not info.get("supported"):
            print(
                f"Unsupported MenuBarAgent executable slice: {info['arch']} "
                "(expected arm64e or arm64e.x1).",
                file=sys.stderr,
            )
            raise SystemExit(1)
        print(info["arch"], flush=True)
        return
    if args.audit:
        if args.audit == "enable":
            flag = set_scene_audit_enabled(True)
            print(f"Enabled scene audit: {flag}", flush=True)
        elif args.audit == "disable":
            flag = set_scene_audit_enabled(False)
            print(f"Disabled scene audit: {flag}", flush=True)
        elif args.audit == "clear":
            cleared = clear_scene_audit()
            print(f"Cleared scene audit log: {cleared}", flush=True)
        else:
            summary = summarize_scene_audit()
            if args.json:
                print(json.dumps(summary, indent=2, sort_keys=True), flush=True)
            else:
                state_word = "enabled" if summary["enabled"] else "disabled"
                print(
                    f"Scene audit: {state_word}; records={summary['total_records']}, "
                    f"clients={len(summary['clients_seen'])}, flagged={len(summary['flagged_scenes'])}",
                    flush=True,
                )
                for item in summary["flagged_scenes"]:
                    flags = ", ".join(item.get("flags") or [])
                    print(f"  Flagged: {item.get('client') or 'unknown'} [{item.get('role')}] -> {flags}", flush=True)
        return
    if args.check_build:
        build = current_build()
        if is_supported_build(build):
            return
        reason = unverified_build_reason()
        if reason:
            print(
                f"Warning: OS build {build} is unverified; continuing because {reason}.",
                file=sys.stderr,
            )
            return
        print(
            f"Supported builds: {', '.join(SUPPORTED_BUILDS)} (current: {build}). "
            f"Set {ALLOW_UNVERIFIED_ENV}=1 or pass --allow-unverified to try an unverified build.",
            file=sys.stderr,
        )
        raise SystemExit(1)
    if args.check_install_env:
        check_install_env()
        return
    if args.doctor:
        print_doctor(force_debugger=args.debugger, as_json=args.json)
        return
    if args.status:
        print_status(args.debugger)
        return
    if args.watch:
        watch()
        return
    if args.ensure:
        ensure(wait=args.wait)
        return
    library_path = Path(LIBRARY)
    with (library_path.parent / "loader.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = load_state()
        try:
            if args.stop_music:
                library = library_path.with_name("notch-music.dylib")
                stopped = stop_all_providers(library)
                for spec in PROVIDERS:
                    state.pop(spec.name, None)
                if args.json:
                    print(json.dumps({"stopped": stopped}), flush=True)
                else:
                    for spec in PROVIDERS:
                        if spec.stop_notice and spec.name in stopped:
                            print(spec.stop_notice, flush=True)
            elif args.music_only:
                lldb = find_lldb()
                for spec in PROVIDERS:
                    spec_lib = provider_library(library_path, spec)
                    # Music is the primary provider here: report its failure.
                    launch = spec.launch_on_install
                    pid = (prepare_provider(spec, spec_lib, lldb, launch=launch) if spec.name == "music"
                           else prepare_spec_safely(spec, spec_lib, lldb, launch=launch))
                    state[spec.name] = process_identity(pid)
            else:
                inject(state, force_debugger=args.debugger)
                for name in MANAGED_COMPONENTS:
                    state.pop(f"{name}_attempts", None)
                    state.pop(f"{name}_paused", None)
        finally:
            save_state(state)


if __name__ == "__main__":
    main()
