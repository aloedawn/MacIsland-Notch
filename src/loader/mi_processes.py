"""Read-only host, executable and process inspection for MacIsland."""

import ctypes
import json
import os
from pathlib import Path
import re
import struct
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional, Tuple

LAUNCHCTL = "/bin/launchctl"
SERVICE = f"gui/{os.getuid()}/com.apple.MenuBarAgent"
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
# Automatic provider attaches wait while the 1-minute load average exceeds
# this many runnable threads per CPU (indexing right after an OS update).
HIGH_LOAD_PER_CPU = 2.0


def system_overloaded(load=None, cpus=None):
    if load is None:
        try:
            load = os.getloadavg()[0]
        except OSError:
            return False
    if cpus is None:
        cpus = os.cpu_count() or 1
    return load > HIGH_LOAD_PER_CPU * cpus


def current_build():
    return subprocess.check_output(["/usr/bin/sw_vers", "-buildVersion"], text=True).strip()


_PROC_ALL_PIDS = 1
_PROC_PIDTBSDINFO = 3
_PROC_PIDPATHINFO_MAXSIZE = 4096
_LIBSYSTEM = None
_LIBSYSTEM_FAILED = False
_CACHED_NATIVE_BUILD = None  # type: Optional[str]


class _ProcBSDInfo(ctypes.Structure):
    _fields_ = [
        ("pbi_flags", ctypes.c_uint32),
        ("pbi_status", ctypes.c_uint32),
        ("pbi_xstatus", ctypes.c_uint32),
        ("pbi_pid", ctypes.c_uint32),
        ("pbi_ppid", ctypes.c_uint32),
        ("pbi_uid", ctypes.c_uint32),
        ("pbi_gid", ctypes.c_uint32),
        ("pbi_ruid", ctypes.c_uint32),
        ("pbi_rgid", ctypes.c_uint32),
        ("pbi_svuid", ctypes.c_uint32),
        ("pbi_svgid", ctypes.c_uint32),
        ("rfu_1", ctypes.c_uint32),
        ("pbi_comm", ctypes.c_char * 16),
        ("pbi_name", ctypes.c_char * 32),
        ("pbi_nfiles", ctypes.c_uint32),
        ("pbi_pgid", ctypes.c_uint32),
        ("pbi_pjobc", ctypes.c_uint32),
        ("e_tdev", ctypes.c_uint32),
        ("e_tpgid", ctypes.c_uint32),
        ("pbi_nice", ctypes.c_int32),
        ("pbi_start_tvsec", ctypes.c_uint64),
        ("pbi_start_tvusec", ctypes.c_uint64),
    ]


def _load_libsystem():
    global _LIBSYSTEM, _LIBSYSTEM_FAILED
    if _LIBSYSTEM is not None:
        return _LIBSYSTEM
    if _LIBSYSTEM_FAILED or sys.platform != "darwin":
        return None
    try:
        lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        lib.sysctlbyname.argtypes = [
            ctypes.c_char_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t),
            ctypes.c_void_p, ctypes.c_size_t,
        ]
        lib.sysctlbyname.restype = ctypes.c_int
        lib.proc_listpids.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_int]
        lib.proc_listpids.restype = ctypes.c_int
        lib.proc_pidinfo.argtypes = [
            ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int,
        ]
        lib.proc_pidinfo.restype = ctypes.c_int
        lib.proc_pidpath.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
        lib.proc_pidpath.restype = ctypes.c_int
        _LIBSYSTEM = lib
        return lib
    except (OSError, AttributeError):
        _LIBSYSTEM_FAILED = True
        return None


def native_current_build():
    # type: () -> Optional[str]
    """Read kern.osversion via sysctlbyname without spawning sw_vers."""
    global _CACHED_NATIVE_BUILD
    if _CACHED_NATIVE_BUILD is not None:
        return _CACHED_NATIVE_BUILD
    lib = _load_libsystem()
    if lib is None:
        return None
    buf = ctypes.create_string_buffer(64)
    size = ctypes.c_size_t(len(buf))
    if lib.sysctlbyname(b"kern.osversion", buf, ctypes.byref(size), None, 0) != 0:
        return None
    value = buf.value.decode("utf-8", errors="ignore").strip()
    if value:
        _CACHED_NATIVE_BUILD = value
        return value
    return None


def native_process_identities(executables):
    # type: (Dict[str, str]) -> Optional[Dict[str, List[str]]]
    """Return {name: ['pid@ctime', ...]} for current-user targets via libproc."""
    lib = _load_libsystem()
    if lib is None:
        return None
    nbytes = lib.proc_listpids(_PROC_ALL_PIDS, 0, None, 0)
    if nbytes <= 0:
        return None
    count = (nbytes // ctypes.sizeof(ctypes.c_int)) + 64
    pids = (ctypes.c_int * count)()
    actual = lib.proc_listpids(_PROC_ALL_PIDS, 0, pids, ctypes.sizeof(pids))
    if actual <= 0:
        return None

    uid = os.getuid()
    by_exe = {exe: name for name, exe in executables.items()}
    expected_names = {Path(exe).name.encode("utf-8", errors="surrogateescape") for exe in executables.values()}
    expected_comms = {name[:15] for name in expected_names}
    results = {name: [] for name in executables}  # type: Dict[str, List[str]]
    info = _ProcBSDInfo()
    info_size = ctypes.sizeof(info)
    pathbuf = ctypes.create_string_buffer(_PROC_PIDPATHINFO_MAXSIZE)
    npids = actual // ctypes.sizeof(ctypes.c_int)

    for idx in range(npids):
        pid = pids[idx]
        if pid <= 0:
            continue
        if lib.proc_pidinfo(pid, _PROC_PIDTBSDINFO, 0, ctypes.byref(info), info_size) != info_size:
            continue
        if info.pbi_uid != uid:
            continue
        raw_name = info.pbi_name
        raw_comm = info.pbi_comm
        if raw_name and raw_name not in expected_names and raw_comm not in expected_comms:
            continue
        plen = lib.proc_pidpath(pid, pathbuf, _PROC_PIDPATHINFO_MAXSIZE)
        if plen <= 0:
            continue
        exe = pathbuf.value.decode("utf-8", errors="surrogateescape")
        name = by_exe.get(exe)
        if name is not None:
            results[name].append(f"{pid}@{time.ctime(info.pbi_start_tvsec)}")
    return results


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


BEST_SLICE_SWIFT = """\
import Darwin
typealias BestSlice = @convention(c) (UnsafePointer<CChar>, @convention(block) (UnsafeRawPointer, UInt64, Int) -> Void) -> Int32
guard let sym = dlsym(dlopen(nil, RTLD_NOW), "macho_best_slice") else { exit(2) }
let bestSlice = unsafeBitCast(sym, to: BestSlice.self)
let status = CommandLine.arguments[1].withCString { p in
  bestSlice(p) { header, _, _ in
    let cpu = header.load(fromByteOffset: 4, as: UInt32.self)
    let subtype = header.load(fromByteOffset: 8, as: UInt32.self) & 0xffffff
    print(cpu, subtype)
  }
}
exit(status)
"""


def probe_best_slice(exe_path):
    # type: (Path) -> Optional[Tuple[int, int]]
    """Ask dyld which (cpu type, subtype) it would launch, or None if it cannot say."""
    try:
        probe = subprocess.run(
            ["/usr/bin/xcrun", "swift", "-e", BEST_SLICE_SWIFT, str(exe_path)],
            capture_output=True, text=True, timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    parts = (probe.stdout or "").strip().split()
    if probe.returncode == 0 and len(parts) == 2 and all(p.isdecimal() for p in parts):
        return int(parts[0]), int(parts[1])
    return None


def detect_executable_arch(executable=MENUBAR_EXE):
    # type: (str) -> Dict[str, Any]
    """Detect the arm64e slice macOS selects for executable (supports arm64e and arm64e.x1)."""
    exe_path = Path(executable)
    available = macho_slices(exe_path)
    if sys.platform == "darwin" and exe_path.is_file():
        best = probe_best_slice(exe_path)
        if best is not None:
            cpu_type, cpu_subtype = best
            cpu_subtype &= 0xFFFFFF
            return {
                "arch": _arch_name_for_cpu(cpu_type, cpu_subtype),
                "supported": cpu_type == CPU_TYPE_ARM64 and cpu_subtype in ARM64E_SUBTYPES,
                "cpu_subtype": cpu_subtype,
                "available_slices": available,
                "source": "macho_best_slice",
            }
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
        "arch": "unknown",
        "supported": False,
        "cpu_subtype": None,
        "available_slices": available,
        "source": "ambiguous" if len(arm64e_slices) > 1 else "unsupported",
    }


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


def is_library_mapped(pid, library, *, timeout):
    mapped = subprocess.run(
        ["/usr/bin/vmmap", "-w", str(pid)], capture_output=True, text=True, timeout=timeout,
    )
    return mapped.returncode == 0 and has_library_mapping(mapped.stdout, library)


def menu_bar_agent_pid():
    """Return the current MenuBarAgent PID, or None while it is restarting."""
    try:
        output = subprocess.check_output([LAUNCHCTL, "print", SERVICE], text=True)
    except subprocess.CalledProcessError:
        return None
    match = re.search(r"^\s*pid = (\d+)", output, re.MULTILINE)
    return int(match.group(1)) if match else None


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
