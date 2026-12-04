#!/usr/bin/env python3
"""MacIsland Notch Step 1 inspector: static stock-provider census and live scene-audit analyzer."""

from __future__ import annotations

import argparse
import importlib.util
import json
from pathlib import Path
import struct
import subprocess
import sys
import types
from typing import Any

ROOT = Path(__file__).resolve().parents[1]


def _load_loader() -> types.ModuleType:
    """The shipped loader owns the scene-audit flag, log and flag rules; reuse them here."""
    spec = importlib.util.spec_from_file_location("macisland_loader", ROOT / "src/loader/loader.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses in loader.py look themselves up here
    spec.loader.exec_module(module)
    return module


loader = sys.modules.get("macisland_loader") or _load_loader()
DEFAULT_INSTALL_DIR = loader.scene_audit_dir()
AUDIT_FLAG_NAME = loader.AUDIT_FLAG_NAME
AUDIT_LOG_NAME = loader.AUDIT_LOG_NAME

STOCK_TARGETS: tuple[dict[str, str], ...] = (
    {
        "name": "MenuBarAgent",
        "channel": "Compositor (CenterHUD)",
        "binary": "/System/Library/CoreServices/MenuBarAgent.app/Contents/MacOS/MenuBarAgent",
        "bundle_id": "com.apple.MenuBarAgent",
    },
    {
        "name": "NowPlayingUI (Music)",
        "channel": "ElementRegistry (family 0)",
        "binary": "/System/Library/CoreServices/MediaRemoteUIService.app/Contents/MacOS/MediaRemoteUIService",
        "bundle_id": "com.apple.MediaRemoteUIService",
    },
    {
        "name": "ClockAngel (Timer/Stopwatch/Alarm)",
        "channel": "ElementRegistry (family 0)",
        "binary": "/System/Library/CoreServices/ClockAngel.app/Contents/MacOS/ClockAngel",
        "bundle_id": "com.apple.ClockAngel",
    },
    {
        "name": "AirDropUI",
        "channel": "ElementRegistry (family 0)",
        "binary": "/System/Library/CoreServices/AirDropUI.app/Contents/MacOS/AirDropUI",
        "bundle_id": "com.apple.Sharing.AirDropUI",
    },
    {
        "name": "VoiceMemos",
        "channel": "ElementRegistry (family 0)",
        "binary": "/System/Applications/VoiceMemos.app/Contents/MacOS/VoiceMemos",
        "bundle_id": "com.apple.VoiceMemos",
    },
    {
        "name": "MusicRecognitionMac (Shazam)",
        "channel": "ElementRegistry (family 0)",
        "binary": "/System/Library/CoreServices/MusicRecognitionMac.app/Contents/MacOS/MusicRecognitionMac",
        "bundle_id": "com.apple.musicrecognition.mac",
    },
    {
        "name": "screencaptureui (Screen Recording)",
        "channel": "ElementRegistry (family 0)",
        "binary": "/System/Library/CoreServices/screencaptureui.app/Contents/MacOS/screencaptureui",
        "bundle_id": "com.apple.screencaptureui",
    },
    {
        "name": "WidgetRenderer_Activities (Live Activities)",
        "channel": "ElementRegistry / ActivityKit",
        "binary": "/System/Library/CoreServices/WidgetRenderer_Activities.app/Contents/MacOS/WidgetRenderer_Activities",
        "bundle_id": "com.apple.chrono.WidgetRenderer-Activities",
    },
    {
        "name": "ControlCenter (9 System Banners + AVModule)",
        "channel": "MenuBarClient (family 1) + ElementRegistry",
        "binary": "/System/Library/CoreServices/ControlCenter.app/Contents/MacOS/ControlCenter",
        "bundle_id": "com.apple.controlcenter",
    },
    {
        "name": "Siri AI (Campo / Spotlight)",
        "channel": "Campo Zone",
        "binary": "/System/Applications/Siri AI.app/Contents/MacOS/Siri AI",
        "bundle_id": "com.apple.Siri",
    },
    {
        "name": "NotificationCenter",
        "channel": "MenuBarClient",
        "binary": "/System/Library/CoreServices/NotificationCenter.app/Contents/MacOS/NotificationCenter",
        "bundle_id": "com.apple.notificationcenterui",
    },
    {
        "name": "PreloginSystemBannerRenderer",
        "channel": "MenuBarClient (family 1)",
        "binary": "/System/Library/CoreServices/PreloginSystemBannerRenderer.app/Contents/MacOS/PreloginSystemBannerRenderer",
        "bundle_id": "com.apple.PreloginSystemBannerRenderer",
    },
    {
        "name": "SidecarDisplayAgent",
        "channel": "MenuBarClient (family 1)",
        "binary": "/usr/libexec/SidecarDisplayAgent",
        "bundle_id": "com.apple.SidecarDisplayAgent",
    },
    {
        "name": "assessmentagent",
        "channel": "MenuBarClient (family 1)",
        "binary": "/usr/libexec/assessmentagent",
        "bundle_id": "com.apple.assessmentagent",
    },
)

HUD_FRAMEWORKS = (
    "ElementRegistry",
    "ElementRegistryClient",
    "ElementRegistryFoundation",
    "MenuBarClient",
    "ActivityUIServices",
    "CampoUIInternal",
    "ChronoUIServices",
    "WidgetRenderer",
    "NowPlayingUI",
)


def _read_cstring(buf: bytes, offset: int) -> str:
    if offset < 0 or offset >= len(buf):
        return ""
    end = buf.find(b"\x00", offset)
    if end < 0:
        end = min(len(buf), offset + 256)
    return buf[offset:end].decode("utf-8", errors="replace")


def extract_arm64_slice(data: bytes) -> bytes:
    if len(data) < 32:
        return data
    magic = struct.unpack_from(">I", data, 0)[0]
    if magic == 0xCAFEBABE:
        nfat = struct.unpack_from(">I", data, 4)[0]
        for idx in range(nfat):
            cputype, _, offset, size, _ = struct.unpack_from(">IIIII", data, 8 + idx * 20)
            if cputype == 0x0100000C:  # CPU_TYPE_ARM64
                return data[offset : offset + size]
    return data


def parse_swift_obstruction_fields(binary_path: Path) -> list[str]:
    """Read __swift5_fieldmd from an arm64 Mach-O binary and return HUD/obstruction field names."""
    if not binary_path.is_file():
        return []
    raw = extract_arm64_slice(binary_path.read_bytes())
    if len(raw) < 32 or struct.unpack_from("<I", raw, 0)[0] != 0xFEEDFACF:
        return []
    _, _, _, _, ncmds, _, _, _ = struct.unpack_from("<IIIIIIII", raw, 0)
    sections: dict[str, tuple[int, int, int]] = {}
    pos = 32
    for _ in range(ncmds):
        if pos + 8 > len(raw):
            break
        cmd, cmdsize = struct.unpack_from("<II", raw, pos)
        if cmd == 0x19:  # LC_SEGMENT_64
            nsects = struct.unpack_from("<I", raw, pos + 64)[0]
            spos = pos + 72
            for _ in range(nsects):
                sectname = raw[spos : spos + 16].split(b"\x00", 1)[0].decode("ascii", errors="ignore")
                addr, size, offset = struct.unpack_from("<QQI", raw, spos + 32)
                sections[sectname] = (addr, size, offset)
                spos += 80
        pos += cmdsize

    if "__swift5_fieldmd" not in sections or "__swift5_reflstr" not in sections:
        return []
    _, f_size, f_off = sections["__swift5_fieldmd"]
    _, _, r_off = sections["__swift5_reflstr"]
    if r_off == 0 or f_off == 0:
        return []

    keywords = (
        "obstruction",
        "jindo",
        "cutout",
        "inertpill",
        "sensorframe",
        "compactleading",
        "compacttrailing",
        "expanded",
        "systembanner",
    )
    hits: set[str] = set()
    p = f_off
    end = min(len(raw), f_off + f_size)
    while p + 16 <= end:
        _, _, _, field_size, num_fields = struct.unpack_from("<iiHHI", raw, p)
        rec = p + 16
        if field_size == 0 or rec + num_fields * field_size > end:
            break
        for i in range(num_fields):
            fp = rec + i * field_size
            name_rel = struct.unpack_from("<i", raw, fp + 8)[0]
            if name_rel != 0:
                fname = _read_cstring(raw, fp + 8 + name_rel)
                if any(k in fname.lower() for k in keywords):
                    hits.add(fname)
        p = rec + num_fields * field_size
    return sorted(hits)


def linked_hud_frameworks(binary_path: Path) -> list[str]:
    if not binary_path.is_file():
        return []
    try:
        out = subprocess.check_output(
            ["/usr/bin/otool", "-L", str(binary_path)],
            text=True,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.CalledProcessError):
        return []
    found = [fw for fw in HUD_FRAMEWORKS if f"/{fw}.framework/" in out]
    return sorted(set(found))


def collect_census() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for item in STOCK_TARGETS:
        path = Path(item["binary"])
        rows.append(
            {
                "name": item["name"],
                "bundle_id": item["bundle_id"],
                "channel": item["channel"],
                "binary": str(path),
                "present": path.is_file(),
                "frameworks": linked_hud_frameworks(path),
                "hud_fields": parse_swift_obstruction_fields(path),
            }
        )
    return rows


def analyze_scene_record(record: dict[str, Any]) -> dict[str, Any]:
    """The loader's verdict plus the raw geometry the markdown report prints."""
    native = record.get("native") or {}
    patched = record.get("patched") or {}
    notch = record.get("notch") or {}
    viewport = record.get("viewport") or {}
    _as_float = loader._audit_float
    verdict = loader._analyze_audit_record(record)
    return {
        **{key: verdict[key] for key in ("client", "elementKind", "role", "layoutMode", "family")},
        "notch": {"w": _as_float(notch.get("w")), "h": _as_float(notch.get("h"))},
        "viewport": {"w": _as_float(viewport.get("w")), "h": _as_float(viewport.get("h"))},
        "nativeMin": native.get("min"),
        "nativeMax": native.get("max"),
        "nativeMargins": native.get("margins"),
        "nativeActivityMetrics": native.get("activityMetrics"),
        "patchedMin": patched.get("min") or {},
        "patchedMax": patched.get("max") or {},
        "patchedMargins": patched.get("margins") or {},
        "patchedActivityMetrics": patched.get("activityMetrics"),
        "shortHeight": _as_float((record.get("policy") or {}).get("shortHeight")) or 0.0,
        **{key: verdict[key] for key in ("minUsableWing", "viewportUsableWing", "activityUsableWing", "flags")},
    }


def summarize_audit_log(log_path: Path) -> dict[str, Any]:
    if not log_path.is_file():
        return {"scene_groups": [], "short_host_events": [], "total_records": 0}
    grouped: dict[str, dict[str, Any]] = {}
    jitter_roles: set[str] = set()
    short_events: list[dict[str, Any]] = []
    total = 0
    for raw_line in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        total += 1
        event = rec.get("event")
        if event == "scene_settings":
            analyzed = analyze_scene_record(rec)
            key = json.dumps(
                [rec.get("client"), rec.get("elementKind"), analyzed["role"], rec.get("layoutMode"), rec.get("family")],
                sort_keys=True,
            )
            if "COMPACT_TRANSITION_MARGIN_JITTER" in analyzed["flags"]:
                jitter_roles.add(key)
            if key in jitter_roles and "COMPACT_TRANSITION_MARGIN_JITTER" not in analyzed["flags"]:
                analyzed["flags"] = [f for f in analyzed["flags"] if f != "OK"] + ["COMPACT_TRANSITION_MARGIN_JITTER"]
            grouped[key] = analyzed
        elif event == "short_host":
            short_events.append(rec)
    return {
        "total_records": total,
        "scene_groups": list(grouped.values()),
        "short_host_events": short_events,
    }


def format_markdown_report(summary: dict[str, Any]) -> str:
    lines = [
        f"# MacIsland Scene Audit Summary ({summary['total_records']} records)",
        "",
        "| Client | Role | Mode | Family | Native Min..Max | Patched Min..Max | Viewport | Min Wing | Flags |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for g in summary["scene_groups"]:
        nmin = g.get("nativeMin") or {}
        nmax = g.get("nativeMax") or {}
        pmin = g.get("patchedMin") or {}
        pmax = g.get("patchedMax") or {}
        vp = g.get("viewport") or {}
        lines.append(
            f"| `{g.get('client')}` | `{g.get('role')}` | `{g.get('layoutMode')}` | `{g.get('family')}` "
            f"| `{nmin.get('w')}x{nmin.get('h')} .. {nmax.get('w')}x{nmax.get('h')}` "
            f"| `{pmin.get('w')}x{pmin.get('h')} .. {pmax.get('w')}x{pmax.get('h')}` "
            f"| `{vp.get('w')}x{vp.get('h')}` | `{g.get('minUsableWing')}` "
            f"| `{', '.join(g.get('flags', []))}` |"
        )
    if summary["short_host_events"]:
        lines.extend(["", f"Short-host adjustments recorded: `{len(summary['short_host_events'])}`"])
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dir",
        type=Path,
        default=DEFAULT_INSTALL_DIR,
        help="MacIsland runtime directory (default: ~/Library/MacIsland)",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("enable", help="enable live scene-audit.jsonl telemetry immediately")
    sub.add_parser("disable", help="disable live scene-audit.jsonl telemetry immediately")
    sub.add_parser("clear", help="delete existing scene-audit.jsonl")
    sub.add_parser("status", help="print audit status and record count")

    p_census = sub.add_parser("census", help="inspect stock macOS 27.3 CenterHUD binaries")
    p_census.add_argument("--json", action="store_true", help="output JSON")

    p_report = sub.add_parser("report", help="analyze scene-audit.jsonl for B안 wing/clearance issues")
    p_report.add_argument("--log", type=Path, help="override path to scene-audit.jsonl")
    p_report.add_argument("--json", action="store_true", help="output JSON")

    args = parser.parse_args(argv)
    install_dir: Path = args.dir
    flag = install_dir / AUDIT_FLAG_NAME
    log_path = install_dir / AUDIT_LOG_NAME

    if args.cmd == "enable":
        loader.set_scene_audit_enabled(True, install_dir)
        print(f"Enabled scene audit: {flag}")
        return 0
    if args.cmd == "disable":
        loader.set_scene_audit_enabled(False, install_dir)
        print(f"Disabled scene audit: {flag}")
        return 0
    if args.cmd == "clear":
        loader.clear_scene_audit(install_dir)
        print(f"Cleared audit log: {log_path}")
        return 0
    if args.cmd == "status":
        summary = summarize_audit_log(log_path)
        print(
            json.dumps(
                {
                    "enabled": flag.is_file(),
                    "log_exists": log_path.is_file(),
                    "total_records": summary["total_records"],
                    "distinct_scene_groups": len(summary["scene_groups"]),
                },
                indent=2,
            )
        )
        return 0
    if args.cmd == "census":
        rows = collect_census()
        if args.json:
            print(json.dumps(rows, indent=2, ensure_ascii=False))
        else:
            print("| Binary | Channel | Present | HUD Frameworks | Obstruction/HUD Fields |")
            print("|---|---|---|---|---|")
            for r in rows:
                fws = ", ".join(r["frameworks"]) or "-"
                flds = ", ".join(r["hud_fields"][:6]) + (" ..." if len(r["hud_fields"]) > 6 else "")
                print(f"| `{r['name']}` | {r['channel']} | `{r['present']}` | {fws} | `{flds or '-'}` |")
        return 0
    if args.cmd == "report":
        target_log = args.log or log_path
        summary = summarize_audit_log(target_log)
        if args.json:
            print(json.dumps(summary, indent=2, ensure_ascii=False))
        else:
            print(format_markdown_report(summary))
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
