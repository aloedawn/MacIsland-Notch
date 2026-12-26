"""Inject the Dynamic Island interposer into MenuBarAgent and keep it applied."""

import argparse
from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional, Tuple


if __name__ == "__main__":
    sys.dont_write_bytecode = True

import mi_diagnostics
import mi_state
import mi_watch
from mi_diagnostics import (
    AUDIT_FLAG_NAME, AUDIT_LOG_NAME, clear_scene_audit, scene_audit_dir, set_scene_audit_enabled,
)
from mi_processes import (
    AIRDROP_EXE, CLOCK_EXE, CONTROLCENTER_EXE, CPU_TYPE_ARM64, FACETIME_EXE,
    HIGH_LOAD_PER_CPU, LAUNCHCTL, MENUBAR_EXE, MUSIC_EXE, SERVICE, SPOTLIGHT_EXE,
    check_debug_access, current_build, detect_displays, detect_executable_arch, find_lldb,
    has_library_mapping, is_library_mapped, is_traced, macho_slices, menu_bar_agent_pid,
    native_current_build, native_process_identities, parse_sip_status, probe_lldb_attach,
    process_age, process_identity, provider_pid, system_overloaded,
)
from mi_state import REAPPLY_WINDOW, log, prune_expired_attempts, take_attempt
from mi_watch import parse_connected_provider

ENVIRONMENT_KEY = "DYLD_INSERT_LIBRARIES"
LIBRARY = str(Path.home() / "Library/MacIsland/island.dylib")
ALLOW_UNVERIFIED_ENV = "MACISLAND_ALLOW_UNVERIFIED_BUILD"
ALLOW_UNVERIFIED_FILE_NAME = "allow-unverified"
# Single source of truth for verified OS builds. Every native hook resolves
# symbols and verifies layouts at runtime; this list gates checked builds.
SUPPORTED_BUILDS = ("26C5035r", "26C5047e", "26C5056a", "26C60", "26D5036g", "26D5036l")
# Readiness is read through a fresh debugger attachment. Wait progressively,
# rather than attaching repeatedly while the provider's main queue is busy.
PROVIDER_READY_DELAYS = (0.15, 0.35, 0.75, 1.5, 2.5)
# LLDB bounds each injected call itself (-t, microseconds) and then restores the
# thread. The outer limit only catches an LLDB that hangs; it must stay far
# above attach time on a loaded system, because killing LLDB while a call is in
# flight leaves the hijacked thread returning into the executable's entry
# point (LLDB's call return address), which re-runs main() inside the provider.
PROVIDER_EXPR_TIMEOUT_US = 10_000_000
PROVIDER_LLDB_TIMEOUT = 180
# Results of an injected call that never reached the provider library's function.
CALL_NO_SYMBOL = -100
CALL_NOT_LOADED = -101
# AirDropUI and MacInCallService start only when someone AirDrops to this Mac
# or calls it, and the prompt they show is what the user is about to click.
# Each provider attach stops the process for seconds (two attaches per patch),
# so a fresh on-demand provider is left alone until it has run this long.
ON_DEMAND_SETTLE_SECONDS = 120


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


class TaintedProviderError(RuntimeError):
    """A timed-out operation may only be recovered on its original instance."""

    def __init__(self, message, pid, identity):
        super().__init__(message)
        self.pid = pid
        self.identity = identity


def state_path():
    return Path(LIBRARY).with_name("loader-state.json")


def load_state():
    return mi_state.read_state(state_path())


def save_state(state):
    mi_state.write_state(state_path(), state)


def paused_components(state, now):
    return mi_state.paused_components(state, now, MANAGED_COMPONENTS)


def allow_unverified_path():
    return Path(LIBRARY).with_name(ALLOW_UNVERIFIED_FILE_NAME)


def is_private_to_user(info, is_expected_type):
    """Whether an lstat result is ours, of the expected type, and not shared-writable."""
    return is_expected_type(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o022


def has_persisted_allow_unverified():
    try:
        info = allow_unverified_path().lstat()
    except OSError:
        return False
    return is_private_to_user(info, stat.S_ISREG)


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


def installed_library_arches(target_arch=None):
    # type: (Optional[str]) -> Dict[str, Any]
    slices = {}
    for key, name in (("island", None), ("provider", "notch-music.dylib"), ("call", "notch-call.dylib")):
        path = Path(LIBRARY).with_name(name) if name else Path(LIBRARY)
        slices[key] = macho_slices(path) if path.is_file() else []
    mismatch = bool(target_arch) and any(found and target_arch not in found for found in slices.values())
    return {**slices, "mismatch": mismatch}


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
        if not is_private_to_user(path.lstat(), expected):
            raise RuntimeError(
                f"{path} must be owned by the current user, not be a symbolic link, "
                "and not be group- or world-writable")


def sip_allows_debugging(raw_output=None):
    # type: (Optional[str]) -> bool
    return bool(parse_sip_status(raw_output)["allows_debugging"])


def provider_settling(spec, pid):
    """True while an on-demand provider may still be showing its first prompt."""
    if not spec.on_demand or not pid:
        return False
    age = process_age(pid)
    # An unreadable age usually means the provider just exited; never attach blind.
    return age is None or age < ON_DEMAND_SETTLE_SECONDS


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
        if (current_pid and current_pid != previous_pid
                and is_library_mapped(current_pid, library_path, timeout=20)):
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
            if is_library_mapped(pid, library_path, timeout=timeout):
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


def open_provider(spec, *, check):
    subprocess.run(["/usr/bin/open", "-gj", "-b", spec.bundle], check=check, timeout=15)


def wait_for_provider_exit(pid, get_pid):
    """Wait up to five seconds for ``pid`` to stop being the active provider."""
    for _ in range(50):
        if get_pid() != pid:
            return True
        time.sleep(0.1)
    return False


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
        if not is_private_to_user(target_dir.lstat(), stat.S_ISDIR):
            raise RuntimeError(f"Untrusted container library directory: {target_dir}")
    else:
        target_dir.mkdir(mode=0o700)
        target_dir.chmod(0o700)
    mi_state.check_call_destination(target, library)
    source_bytes = library.read_bytes()
    needs_write = True
    if target.exists() and not target.is_symlink():
        t_info = target.lstat()
        if (
            is_private_to_user(t_info, stat.S_ISREG)
            and t_info.st_size == len(source_bytes)
            and target.read_bytes() == source_bytes
        ):
            needs_write = False
    if needs_write:
        mi_state.write_entry(target, source_bytes, 0o755)
    require_trusted_library(target)
    return target


def available_provider_pid(pid, get_pid):
    if get_pid() != pid:
        raise RuntimeError("The UI provider restarted")
    if is_traced(pid):
        raise RuntimeError("The UI provider is already being debugged")


def stop_managed_provider(library, get_pid, extra_libraries=()):
    """Release the current provider library before replacement or removal."""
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
    if not wait_for_provider_exit(pid, get_pid):
        raise RuntimeError("The old UI provider is still running")
    return True


def stop_all_providers(library):
    stopped = []
    for spec in PROVIDERS:
        container_lib = provider_container_library(spec)
        extras = (container_lib,) if container_lib is not None else ()
        if stop_managed_provider(provider_library(library, spec), provider_pid_getter(spec), extra_libraries=extras):
            stopped.append(spec.name)
            if spec.restart_on_stop:
                open_provider(spec, check=False)
    return stopped


def launch_provider(spec):
    """Start an on-demand provider and return its PID."""
    get_pid = provider_pid_getter(spec)
    open_provider(spec, check=True)
    for _ in range(50):
        pid = get_pid()
        if pid:
            return pid
        time.sleep(0.1)
    raise RuntimeError(f"The native {spec.name} UI provider did not start")


def provider_call_expression(library, symbol, *, load, allow_unverified):
    """Build the LLDB expression that calls ``symbol`` from ``library`` in a provider.

    It evaluates to the symbol's return code, CALL_NOT_LOADED or CALL_NO_SYMBOL.
    """
    # Encode the filesystem bytes, including spaces and quotes, as a C literal.
    path = '"' + ''.join(f'\\x{byte:02x}' for byte in os.fsencode(library)) + '"'
    # Numeric Darwin dlopen flags (RTLD_NOW=0x2, RTLD_LOCAL=0x4, RTLD_NOLOAD=0x10)
    # with explicit LLDB call-result casts avoid compiling @import Darwin against
    # a cold Clang module cache and stay valid inside LLDB's wrapper function body.
    expr = f'void *h = (void *)dlopen({path}, 0x12); bool resident = h != 0; '
    if load:
        expr += f'if (!h) h = (void *)dlopen({path}, 0x6); '
        if allow_unverified:
            expr += (
                'void (*allow_fn)(int) = h ? (void(*)(int))(void *)dlsym(h, "mi_set_allow_unverified_build") : 0; '
                'if (allow_fn) allow_fn(1); '
            )
    return expr + (
        f'int (*fn)(void) = h ? (int(*)(void))(void *)dlsym(h, "{symbol}") : 0; '
        f'int rc = !h ? {CALL_NOT_LOADED} : (fn ? fn() : {CALL_NO_SYMBOL}); '
        'if (resident) (int)dlclose(h); (int)rc')


def lldb_failure_detail(result):
    """The most useful text LLDB left behind after a failed expression."""
    detail = result.stderr.strip()
    if detail:
        return detail
    errors = [line.strip() for line in result.stdout.splitlines() if "error:" in line]
    if errors:
        return "; ".join(errors)
    output = result.stdout.strip()
    return output.splitlines()[-1] if output else ""


def call_in_provider(spec, pid, lldb, symbol, expression, *, identity, module_cache):
    """Attach to the provider, evaluate ``expression`` and return its integer result."""
    available_provider_pid(pid, provider_pid_getter(spec))
    if not identity or process_identity(pid) != identity:
        raise RuntimeError("Provider instance changed before verification")
    try:
        result = subprocess.run(
            [lldb, "--no-lldbinit", "--batch", "--attach-pid", pid,
             "-O", f"settings set symbols.clang-modules-cache-path {module_cache}",
             "-o", f"expr -a true -t {PROVIDER_EXPR_TIMEOUT_US} -l objc++ -- " + expression,
             "-o", "process detach"], capture_output=True, text=True,
            timeout=PROVIDER_LLDB_TIMEOUT,
        )
    except subprocess.TimeoutExpired as error:
        raise TaintedProviderError(
            f"LLDB did not finish {symbol} in the {spec.name} UI provider within "
            f"{PROVIDER_LLDB_TIMEOUT} s", pid, identity) from error
    match = re.search(r"^\(int\) \$\d+ = (-?\d+)$", result.stdout, re.MULTILINE)
    if result.returncode or not match:
        raise RuntimeError(
            f"Could not verify {symbol} in the {spec.name} UI provider: {lldb_failure_detail(result)}")
    return int(match.group(1))


def prepare_provider(spec, library, lldb, *, launch, expected_identity=None):
    """Install an optional native layout and verify its witness hook."""
    name = spec.name
    if not library.is_file():
        return None
    require_supported_build()
    require_trusted_library(library)
    pid = provider_pid_getter(spec)()
    if pid is None and launch:
        pid = launch_provider(spec)
    if pid is None:
        return None
    identity = process_identity(pid)
    if not identity or (expected_identity and identity != expected_identity):
        raise RuntimeError("Provider instance changed during setup")
    if provider_settling(spec, pid):
        return None
    if not lldb:
        raise RuntimeError(f"LLDB is required for the native {name} layout")

    load_library = stage_provider_library(spec, library)
    allow_unverified = allow_unverified_build()
    with tempfile.TemporaryDirectory(prefix=f"macisland-{name}-") as scratch:
        def invoke(symbol, *, load):
            expression = provider_call_expression(
                load_library, symbol, load=load, allow_unverified=allow_unverified)
            return call_in_provider(spec, pid, lldb, symbol, expression, identity=identity,
                                    module_cache=f"{scratch}/modules")

        enable_symbol = f"mi_{name}_enable"
        rc = invoke(enable_symbol, load=True)
        if rc == CALL_NOT_LOADED:
            raise RuntimeError(f"Could not load {library.name} into the {name} UI provider")
        if rc == CALL_NO_SYMBOL:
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
            state = invoke(f"mi_{name}_status", load=False)
            if state == 1:
                if process_identity(pid) != identity:
                    raise RuntimeError("Provider exited before verification completed")
                print(f"Verified native {name} layout in PID {pid}", flush=True)
                return pid
            if state < 0:
                break
        raise RuntimeError(f"The {name} provider did not accept its native layout (state {state})")


def restart_tainted_provider(spec, pid, identity):
    """Replace a provider whose thread state LLDB may have left inconsistent.

    Nothing about such a process can be trusted (ControlCenter kept running
    with a second NSApplicationMain on its main thread and dropped its hot-key
    handlers), so it is killed outright and relaunched clean.
    """
    get_pid = provider_pid_getter(spec)
    if not pid or not identity or get_pid() != pid or process_identity(pid) != identity:
        return False
    try:
        os.kill(int(pid), signal.SIGKILL)
    except ProcessLookupError:
        return False
    if not wait_for_provider_exit(pid, get_pid):
        raise RuntimeError("Original provider did not exit")
    if spec.restart_on_stop:
        open_provider(spec, check=False)
    return True


def prepare_spec_safely(spec, library, lldb, *, launch, expected_identity=None):
    """Optional provider layouts must never prevent the island from loading."""
    try:
        return prepare_provider(spec, library, lldb, launch=launch, expected_identity=expected_identity)
    except TaintedProviderError as error:
        try:
            restarted = restart_tainted_provider(spec, error.pid, error.identity)
        except Exception as recovery_error:
            log(f"Native {spec.name} recovery skipped: {recovery_error}", error=True)
            return None
        log(f"Native {spec.name} setup aborted: {error}; "
            + ("restarted the provider so it runs unmodified" if restarted else "original instance gone"),
            error=True)
        return None
    except Exception as error:
        log(f"Native {spec.name} setup skipped: {error}", error=True)
        return None


def apply_providers(library_path, state, *, automatic, lldb=None, require_music=False):
    """One scheduling policy for startup, watcher checks and manual refresh."""
    for spec in PROVIDERS:
        library = provider_library(library_path, spec)
        required = require_music and spec.name == "music"
        if automatic and not library.is_file():
            continue
        try:
            identity = None
            if automatic or spec.on_demand:
                pid = provider_pid_getter(spec)()
                identity = process_identity(pid)
                marker = f"{spec.name}_settling"
                if not identity or identity == state.get(spec.name):
                    state.pop(marker, None)
                    if automatic:
                        continue
                if provider_settling(spec, pid):
                    if identity and state.get(marker) != identity:
                        log(f"{spec.name}: waiting for the initial prompt to settle")
                        state[marker] = identity
                    state.pop(spec.name, None)
                    continue
                state.pop(marker, None)
            if automatic:
                if not take_attempt(state, spec.name):
                    continue
                log(f"{spec.name.capitalize()} UI provider {identity} is not patched; applying")
                if not lldb:
                    lldb = find_lldb(required=False)
            prepare = prepare_provider if required else prepare_spec_safely
            patched = prepare(spec, library, lldb, launch=spec.launch_on_install and not automatic,
                              expected_identity=identity)
            state[spec.name] = process_identity(patched)
        except Exception as error:
            if required:
                raise
            log(f"Native {spec.name} setup skipped: {error}", error=True)


def inject(state, *, force_debugger=False, skip_providers=False):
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

    if not skip_providers:
        apply_providers(library_path, state, automatic=False, lldb=lldb)
    return new_pid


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


def automatic_patching_allowed(state):
    """Check the OS build, logging each unsupported or unverified build only once."""
    build = current_build()
    if is_supported_build(build):
        state.pop("unsupported_build", None)
        state.pop("unverified_build", None)
        return True
    reason = unverified_build_reason()
    if reason is None:
        if state.get("unsupported_build") != build:
            log(f"Unsupported OS build {build}; automatic patching paused", error=True)
            state["unsupported_build"] = build
        return False
    state.pop("unsupported_build", None)
    if state.get("unverified_build") != build:
        log(f"OS build {build} is unverified; continuing because {reason}", error=True)
        state["unverified_build"] = build
    return True


def ensure_locked(library_path, state):
    if not automatic_patching_allowed(state):
        return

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
        if not take_attempt(state, "menubar", now=now):
            return
        log(f"MenuBarAgent {menubar} is not patched; applying")
        try:
            inject(state, skip_providers=True)
        except Exception as error:
            log(f"MenuBarAgent patch failed: {error}", error=True)
            return
    if not overloaded:
        apply_providers(library_path, state, automatic=True)


def selected_loader(globally_disabled, force_debugger):
    return "legacy" if globally_disabled and not force_debugger else "debugger"


def instance_report(state, name, identity):
    return {
        "identity": identity,
        "matches_last_recorded": bool(identity) and identity == state.get(name),
    }


def provider_report(state, spec):
    try:
        pid = provider_pid_getter(spec)()
        identity = process_identity(pid)
        report = instance_report(state, spec.name, identity)
        report["settling"] = False
        if pid and not identity:
            report["error"] = "Could not verify the process start time"
        elif spec.on_demand and identity and not report["matches_last_recorded"]:
            age = process_age(pid)
            if age is None:
                report["error"] = "Could not determine the process age"
            else:
                report["settling"] = age < ON_DEMAND_SETTLE_SECONDS
        return report
    except (RuntimeError, OSError, subprocess.SubprocessError) as error:
        return {**instance_report(state, spec.name, None), "settling": False, "error": str(error)}


def print_instance(label, info):
    if info.get("error"):
        print(f"{label}: unavailable ({info['error']})")
        return
    if info.get("settling"):
        print(f"{label}: {info['identity']}; waiting for initial prompt")
        return
    print(f"{label}: {info['identity'] or 'not running'}; "
          f"matches last recorded instance: {info['matches_last_recorded']}")


def print_paused_components(names):
    for name in names:
        print(f"Automatic {name} reapplication paused after repeated attempts")


def print_status(force_debugger):
    state = load_state()
    now = time.time()
    build = current_build()
    globally_disabled = amfi_globally_disabled()
    build_status = "supported" if is_supported_build(build) else format_unverified_status()
    print(f"OS build: {build} ({build_status})")
    print(f"AMFI-disable boot flag active: {globally_disabled}")
    print(f"Selected loader: {selected_loader(globally_disabled, force_debugger)}")
    print(f"Debugger: {find_lldb(required=False) or 'not found'}")
    print_instance("MenuBarAgent", instance_report(state, "menubar", process_identity(menu_bar_agent_pid())))
    for spec in PROVIDERS:
        print_instance(f"{spec.name.capitalize()} UI provider",
                       provider_report(state, spec))
    print_paused_components(paused_components(state, now))


def watch_state_current(library_path):
    """Fast in-process check using sysctl/libproc; avoids spawning subprocesses when idle."""
    if not library_path.is_file():
        return True
    build = native_current_build()
    if not build or not is_supported_build(build):
        return False
    state = load_state()
    if state.get("load_deferred") or state.get("unsupported_build") or state.get("unverified_build"):
        return False
    for component in MANAGED_COMPONENTS:
        if state.get(f"{component}_attempts") or state.get(f"{component}_settling"):
            return False
    executables = {"menubar": MENUBAR_EXE}
    for spec in PROVIDERS:
        if provider_library(library_path, spec).is_file():
            executables[spec.name] = spec.executable
    identities = native_process_identities(executables)
    if identities is None:
        return False
    for name in executables:
        running = identities.get(name, [])
        if not running:
            continue
        if len(running) != 1 or running[0] != state.get(name):
            return False
    return True


_DEFAULT_ENSURE = ensure


def watch(**kwargs):
    def check(*, wait=False):
        if not wait and ensure is _DEFAULT_ENSURE and watch_state_current(Path(LIBRARY)):
            return
        return ensure(wait=wait)

    return mi_watch.watch(check, **kwargs)


def summarize_scene_audit(audit_dir=None, *, start_offset=0):
    return mi_diagnostics.summarize_scene_audit(
        scene_audit_dir() if audit_dir is None else audit_dir, start_offset=start_offset)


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
    providers = {
        spec.name: provider_report(state, spec) for spec in PROVIDERS
    }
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
        "selected_loader": selected_loader(globally_disabled, force_debugger),
        "debugger": lldb,
        "debug_access": debug_access,
        "lldb_probe": lldb_probe,
        "displays": displays,
        "menubar": instance_report(state, "menubar", menubar),
        "providers": providers,
        "paused_components": paused_components(state, now),
        "scene_audit": scene_audit,
    }


def print_scene_audit_totals(summary):
    print(
        f"Scene audit: {'enabled' if summary['enabled'] else 'disabled'}; records={summary['total_records']}, "
        f"clients={len(summary['clients_seen'])}, flagged={len(summary['flagged_scenes'])}",
        flush=True,
    )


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
    print_instance("MenuBarAgent", report["menubar"])
    for spec in PROVIDERS:
        print_instance(f"{spec.name.capitalize()} UI provider", report["providers"][spec.name])
    print_paused_components(report["paused_components"])
    audit = report["scene_audit"]
    if not audit["enabled"] and not audit["log_exists"]:
        print("Scene audit: disabled (enable with `--audit enable` to detect unhandled clients)")
    else:
        print_scene_audit_totals(audit)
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


def run_detect_arch():
    info = detect_executable_arch()
    if not info.get("supported"):
        print(
            f"Unsupported MenuBarAgent executable slice: {info['arch']} "
            "(expected arm64e or arm64e.x1).",
            file=sys.stderr,
        )
        raise SystemExit(1)
    print(info["arch"], flush=True)


def run_audit(action, *, as_json):
    if action == "enable":
        print(f"Enabled scene audit: {set_scene_audit_enabled(True)}", flush=True)
    elif action == "disable":
        print(f"Disabled scene audit: {set_scene_audit_enabled(False)}", flush=True)
    elif action == "clear":
        print(f"Cleared scene audit log: {clear_scene_audit()}", flush=True)
    else:
        summary = summarize_scene_audit()
        if as_json:
            print(json.dumps(summary, indent=2, sort_keys=True), flush=True)
            return
        print_scene_audit_totals(summary)
        for item in summary["flagged_scenes"]:
            flags = ", ".join(item.get("flags") or [])
            print(f"  Flagged: {item.get('client') or 'unknown'} [{item.get('role')}] -> {flags}", flush=True)


def run_check_build():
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


def run_stop_providers(library_path, state, *, as_json):
    stopped = stop_all_providers(library_path)
    for spec in PROVIDERS:
        state.pop(spec.name, None)
    if as_json:
        print(json.dumps({"stopped": stopped}), flush=True)
        return
    for spec in PROVIDERS:
        if spec.stop_notice and spec.name in stopped:
            print(spec.stop_notice, flush=True)


def run_providers_only(library_path, state):
    apply_providers(library_path, state, automatic=False, lldb=find_lldb(), require_music=True)


def run_full_load(state, *, force_debugger):
    inject(state, force_debugger=force_debugger)
    for name in MANAGED_COMPONENTS:
        state.pop(f"{name}_attempts", None)
        state.pop(f"{name}_paused", None)


def run_locked(args):
    """Run the commands that change services, holding loader.lock throughout."""
    library_path = Path(LIBRARY)
    with (library_path.parent / "loader.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = load_state()
        try:
            if args.stop_music:
                run_stop_providers(library_path, state, as_json=args.json)
            elif args.music_only:
                run_providers_only(library_path, state)
            else:
                run_full_load(state, force_debugger=args.debugger)
        finally:
            save_state(state)


def build_parser():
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
    return parser


def main():
    args = build_parser().parse_args()
    if args.emit_builds_header:
        sys.stdout.write(format_supported_builds_header())
    elif args.detect_arch:
        run_detect_arch()
    elif args.audit:
        run_audit(args.audit, as_json=args.json)
    elif args.check_build:
        run_check_build()
    elif args.check_install_env:
        check_install_env()
    elif args.doctor:
        print_doctor(force_debugger=args.debugger, as_json=args.json)
    elif args.status:
        print_status(args.debugger)
    elif args.watch:
        watch()
    elif args.ensure:
        ensure(wait=args.wait)
    else:
        run_locked(args)


if __name__ == "__main__":
    main()
