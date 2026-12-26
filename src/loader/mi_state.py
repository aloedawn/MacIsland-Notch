"""Loader state persistence and per-component retry limits."""

import hashlib
import json
import plistlib
import sys
import tempfile
import time
from pathlib import Path

# Automatic reapplication budget per component. A patch that makes a service
# crash repeatedly must not turn into an endless restart loop.
REAPPLY_LIMIT = 3
REAPPLY_WINDOW = 15 * 60


def log(message, *, error=False):
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{stamp}] {message}", file=sys.stderr if error else sys.stdout, flush=True)


def file_digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def owns_call_copy(path, receipt):
    if path.is_symlink() or path.parent.is_symlink() or not path.is_file():
        return False
    if receipt.get("version") == 1:
        # v1 staged the library on demand, sometimes from an earlier release.
        if "notch-call.dylib" not in receipt["files"]:
            return False
        data = path.read_bytes()
        return data.startswith(b"\xcf\xfa\xed\xfe") and all(marker in data for marker in
            (b"@rpath/notch-call.dylib", b"_mi_facetime_enable", b"_mi_facetime_status"))
    return file_digest(path) in receipt.get("call_copy_digests", [])


def check_call_destination(path, source):
    if path.is_symlink():
        raise RuntimeError("Refusing to change a symlink in the call container")
    receipt = source.parent / "installation.plist"
    state = plistlib.loads(receipt.read_bytes()) if receipt.is_file() else {}
    if state and not state.get("call_copy_digests"):
        raise RuntimeError("Call container is managed outside this installation")
    if path.exists() and not owns_call_copy(path, state):
        raise RuntimeError("Leaving an unmanaged call container file untouched")


def read_state(path):
    try:
        value = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def write_entry(path, data, mode):
    """Publish a complete file without reusing or deleting another writer's staging name."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False)
    staged = Path(handle.name)
    try:
        with handle:
            handle.write(data)
        staged.chmod(mode)
        staged.replace(path)
    finally:
        staged.unlink(missing_ok=True)


def write_state(path, state):
    write_entry(path, json.dumps(state, sort_keys=True).encode(), 0o600)


def recent_attempts(state, name, now):
    attempts = state.get(f"{name}_attempts")
    if not isinstance(attempts, list):
        return []
    return [t for t in attempts
            if isinstance(t, (int, float)) and 0 <= now - t < REAPPLY_WINDOW]


def paused_components(state, now, components):
    return [name for name in components
            if state.get(f"{name}_paused") and len(recent_attempts(state, name, now)) >= REAPPLY_LIMIT]


def prune_expired_attempts(state, name, now=None):
    now = time.time() if now is None else now
    key = f"{name}_attempts"
    recent = recent_attempts(state, name, now)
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
