"""Watch FrontBoard events with bounded bursts and an independent fallback."""

import os
import select
import signal
import subprocess
import time
from typing import Optional

WATCH_LOG_PREDICATE = (
    'process == "MenuBarAgent" AND subsystem == "com.apple.FrontBoard" '
    'AND eventMessage CONTAINS "Client process connected"'
)
WATCH_FALLBACK_INTERVAL = 300.0
WATCH_UNAVAILABLE_FALLBACK_INTERVAL = 30.0
WATCH_DEBOUNCE = 0.2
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


def parse_connected_provider(line):
    # type: (str) -> Optional[str]
    for token, name in PROVIDER_LOG_TOKENS:
        if token in line:
            return name
    return None


def open_provider_log_stream():
    try:
        return subprocess.Popen(
            ["/usr/bin/log", "stream", "--style", "compact", "--predicate", WATCH_LOG_PREDICATE],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0,
        )
    except OSError:
        return None


class EventReader:
    """Use one buffering layer for both readiness and reads, including split lines."""

    def __init__(self, stdout):
        self.fd = stdout.fileno()
        self.partial = b""
        self.eof = False

    def read(self, timeout):
        ready, _, _ = select.select([self.fd], [], [], max(0, timeout))
        if not ready:
            return None
        data = os.read(self.fd, 65536)
        lines = (self.partial + data).split(b"\n")
        self.eof = not data
        if not self.eof:
            self.partial = lines.pop()[-65536:]
        return any(parse_connected_provider(line.decode("utf-8", errors="replace")) for line in lines)


def close_stream(stream):
    if stream is None:
        return
    try:
        stream.terminate()
        stream.wait(timeout=2)
    except (OSError, subprocess.SubprocessError):
        try:
            stream.kill()
            stream.wait(timeout=2)
        except (OSError, subprocess.SubprocessError):
            pass
    finally:
        if stream.stdout:
            stream.stdout.close()


def watch(ensure, *, fallback_interval=WATCH_FALLBACK_INTERVAL, debounce=WATCH_DEBOUNCE, max_cycles=None):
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

    stream = reader = None
    try:
        ensure(wait=True)
        next_check = time.monotonic() + fallback_interval
        cycles = 0
        while not stop_requested and (max_cycles is None or cycles < max_cycles):
            cycles += 1
            if stream is None:
                stream = open_provider_log_stream()
                reader = EventReader(stream.stdout) if stream and stream.stdout else None
            active_interval = (
                fallback_interval if reader is not None
                else min(fallback_interval, WATCH_UNAVAILABLE_FALLBACK_INTERVAL)
            )
            now = time.monotonic()
            if next_check > now + active_interval:
                next_check = now + active_interval
            remaining = max(0, next_check - now)
            matched = False
            if reader:
                matched = reader.read(remaining)
                if matched and not reader.eof:
                    deadline = min(next_check, time.monotonic() + debounce)
                    while not stop_requested and not reader.eof and time.monotonic() < deadline:
                        if reader.read(deadline - time.monotonic()) is None:
                            break
                if reader.eof:
                    close_stream(stream)
                    stream = reader = None
                    if not matched:
                        time.sleep(min(1.0, remaining))
            else:
                time.sleep(remaining)
            if not stop_requested and (matched or time.monotonic() >= next_check):
                ensure()
                next_interval = (
                    fallback_interval if reader is not None
                    else min(fallback_interval, WATCH_UNAVAILABLE_FALLBACK_INTERVAL)
                )
                next_check = time.monotonic() + next_interval
    finally:
        close_stream(stream)
        for sig, handler in previous_handlers.items():
            signal.signal(sig, handler)
