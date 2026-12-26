#!/usr/bin/env python3
"""Validate MacIsland Notch on a new macOS beta build and draft its support commit.

Stages (each one writes into the same report; any FAIL stops the verdict at FAIL):

  1. preflight  read-only. OS build, executable slice, SIP/LLDB probe (loader --doctor --json)
                and a static census of the stock HUD binaries (audit_island.collect_census),
                diffed against the fingerprint of the last verified build.
  2. tests      the full unittest suite, with the candidate build treated as supported so the
                real-framework clock/banner/Spotlight tests run instead of silently skipping
                (via the MACISLAND_CANDIDATE_BUILD hook in tests/helpers.py).
  3. live       opt-in (--live). Reinstalls from this checkout with --allow-unverified, then
                checks `loader.py --doctor --json`: MenuBarAgent and every running provider
                must be patched or in its initial prompt grace period, nothing paused.
  4. audit      opt-in (--live). Reads only new audit records, walks the operator through a
                short scenario list, then fails on any flagged scene that the last verified
                build did not also flag.

    python3 scripts/validate_build.py                 # stages 1-2, safe to run anytime
    python3 scripts/validate_build.py --live          # all stages (changes the running install)
    python3 scripts/validate_build.py --apply-support # after PASS: edit allowlist, README,
                                                      # rebuild install.sh (no commit, no push)

Output: tests/validation/<build>/report.json and report.md, plus tests/validation/<build>/fingerprint.json.
Lines marked GUESS are assumptions that need Dawn's confirmation.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
LOADER_SRC = ROOT / "src/loader/loader.py"
VALIDATION_DIR = ROOT / "tests/validation"
CANDIDATE_ENV = "MACISLAND_CANDIDATE_BUILD"

# GUESS: these are the scenarios that exercised every hook in past manual checks.
# Each one maps to the scene-audit client we expect to see at least once.
SCENARIOS = (
    ("Play any track in Music or Spotify for ~5 s", "com.apple.MediaRemoteUIService"),
    ("Start a 1-minute timer in Clock (menu bar or Siri)", "com.apple.ClockAngel"),
    ("Change volume and brightness with the keys", "com.apple.controlcenter"),
    ("Open Spotlight (Cmd-Space) on the built-in display, then close it", "com.apple.campo"),
)
# GUESS: providers that must be patched after a live install. Spotlight and banner only
# run on demand, so they are checked only when a process exists.
REQUIRED_PROVIDERS = ("music", "clock")


sys.path.insert(0, str(ROOT / "scripts"))
import audit_island as audit  # noqa: E402

loader = audit.loader


class Report:
    def __init__(self, build: str):
        self.build = build
        self.stages: dict[str, dict[str, Any]] = {}

    def stage(self, name: str, status: str, details: dict[str, Any], notes: list[str]) -> None:
        self.stages[name] = {"status": status, "details": details, "notes": notes}
        mark = {"PASS": "ok", "WARN": "!!", "FAIL": "XX", "SKIP": "--"}[status]
        print(f"[{mark}] {name}: {status}" + (f" ({'; '.join(notes)})" if notes else ""), flush=True)

    @property
    def verdict(self) -> str:
        statuses = [s["status"] for s in self.stages.values()]
        if "FAIL" in statuses:
            return "FAIL"
        if "SKIP" in statuses or "WARN" in statuses:
            return "PARTIAL"
        return "PASS"

    def write(self) -> Path:
        out = VALIDATION_DIR / self.build
        out.mkdir(parents=True, exist_ok=True)
        payload = {
            "build": self.build,
            "verdict": self.verdict,
            "validated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "commit": git("rev-parse", "--short", "HEAD"),
            "stages": self.stages,
        }
        (out / "report.json").write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
        lines = [f"# Build {self.build}: {self.verdict}", ""]
        for name, s in self.stages.items():
            lines.append(f"- **{name}**: {s['status']}" + (f" — {'; '.join(s['notes'])}" if s["notes"] else ""))
        (out / "report.md").write_text("\n".join(lines) + "\n")
        return out


def git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True).stdout.strip()


def run_loader(*args: str, env: dict[str, str] | None = None, timeout: int = 300) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["/usr/bin/python3", str(LOADER_SRC), *args],
        capture_output=True, text=True, timeout=timeout, env={**os.environ, **(env or {})},
    )


def doctor_json() -> dict[str, Any]:
    result = run_loader("--doctor", "--json")
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or "loader --doctor failed")
    return json.loads(result.stdout)


# ---------------------------------------------------------------- stage 1: preflight

def last_verified_fingerprint() -> tuple[str | None, dict[str, Any] | None]:
    """Newest fingerprint among SUPPORTED_BUILDS that has been recorded."""
    for build in reversed(loader.SUPPORTED_BUILDS):
        path = VALIDATION_DIR / build / "fingerprint.json"
        if path.is_file():
            return build, json.loads(path.read_text())
    return None, None


def fingerprint() -> dict[str, Any]:
    rows = audit.collect_census()
    return {r["name"]: {"present": r["present"], "frameworks": r["frameworks"], "hud_fields": r["hud_fields"]}
            for r in rows}


def diff_fingerprints(old: dict[str, Any], new: dict[str, Any]) -> dict[str, Any]:
    changes: dict[str, Any] = {}
    for name in sorted(set(old) | set(new)):
        a, b = old.get(name, {}), new.get(name, {})
        entry = {}
        if a.get("present") != b.get("present"):
            entry["present"] = [a.get("present"), b.get("present")]
        for key in ("frameworks", "hud_fields"):
            removed = sorted(set(a.get(key, [])) - set(b.get(key, [])))
            added = sorted(set(b.get(key, [])) - set(a.get(key, [])))
            if removed or added:
                entry[key] = {"removed": removed, "added": added}
        if entry:
            changes[name] = entry
    return changes


def stage_preflight(report: Report) -> None:
    notes: list[str] = []
    status = "PASS"
    doctor = doctor_json()
    arch = doctor["architecture"]["menubar_selected"]
    if not arch.get("supported"):
        status = "FAIL"
        notes.append(f"unsupported MenuBarAgent slice {arch.get('arch')}")
    if not doctor["sip"]["allows_debugging"]:
        status = "FAIL"
        notes.append("SIP debugging restriction is on")
    probe = doctor.get("lldb_probe")
    if not probe or not probe.get("ok"):
        status = "FAIL"
        notes.append("LLDB attach probe did not pass")
    if not any(d.get("builtin") and d.get("notch") for d in doctor["displays"]):
        status = "FAIL"
        notes.append("no built-in notched display detected")

    current = fingerprint()
    base_build, base = last_verified_fingerprint()
    changes = diff_fingerprints(base, current) if base else None
    if base is None:
        status = "WARN" if status == "PASS" else status
        notes.append("no fingerprint of a verified build yet; recorded this one only")
    elif changes:
        # A removed HUD field is exactly how 26C5056a broke ClockAngel (topInset -> obstructionHeight).
        removed = {n: c for n, c in changes.items() if any(c.get(k, {}).get("removed") for k in ("frameworks", "hud_fields")) or "present" in c}
        if removed:
            status = "WARN" if status == "PASS" else status
            notes.append(f"HUD layout changed vs {base_build} in: {', '.join(removed)} (review hooks)")

    out = VALIDATION_DIR / report.build
    out.mkdir(parents=True, exist_ok=True)
    (out / "fingerprint.json").write_text(json.dumps(current, indent=2, sort_keys=True) + "\n")
    report.stage("preflight", status, {
        "arch": arch, "sip": doctor["sip"], "lldb_probe": probe, "displays": doctor["displays"],
        "baseline_build": base_build, "fingerprint_changes": changes,
    }, notes)


# ---------------------------------------------------------------- stage 2: tests

def stage_tests(report: Report) -> None:
    env = {**os.environ, CANDIDATE_ENV: report.build}
    result = subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"],
        cwd=ROOT, capture_output=True, text=True, env=env, timeout=1800,
    )
    tail = result.stderr.strip().splitlines()[-1] if result.stderr.strip() else ""
    skipped = re.findall(r"^(test\S+) .*\.\.\. skipped '(.*)'$", result.stderr, re.MULTILINE)
    gate_builds = (*loader.SUPPORTED_BUILDS, report.build)
    build_skips = [name for name, why in skipped if any(b in why for b in gate_builds)]
    notes = [tail]
    if result.returncode:
        status = "FAIL"
    elif build_skips:
        # Means helpers.py does not honor MACISLAND_CANDIDATE_BUILD yet.
        status = "WARN"
        notes.append(f"{len(build_skips)} real-framework tests skipped by the build gate")
    else:
        status = "PASS"
    failures = re.findall(r"^(?:FAIL|ERROR): (\S+)", result.stderr, re.MULTILINE)
    report.stage("tests", status, {"returncode": result.returncode, "failures": failures,
                                   "build_gate_skips": build_skips}, notes)


# ---------------------------------------------------------------- stage 3: live install

def stage_live(report: Report) -> None:
    # GUESS: reinstalling from the checkout is the right way to get a dylib whose
    # supported-builds.h matches this tree. --allow-unverified persists until a
    # normal reinstall, which --apply-support reminds about.
    result = subprocess.run(["/bin/bash", str(ROOT / "install.sh"), "--allow-unverified"],
                            cwd=ROOT, capture_output=True, text=True, timeout=900)
    if result.returncode:
        report.stage("live", "FAIL", {"install_stderr": result.stderr[-4000:]}, ["install.sh failed"])
        return
    time.sleep(5)
    doctor = doctor_json()
    notes: list[str] = []
    status = "PASS"
    if not doctor["menubar"]["matches_last_recorded"]:
        status = "FAIL"
        notes.append("MenuBarAgent is not the patched instance")
    deferred = []
    on_demand = {spec.name for spec in loader.PROVIDERS if spec.on_demand}
    for name, info in doctor["providers"].items():
        if info.get("error"):
            status = "FAIL"
            notes.append(f"{name} state unavailable")
            continue
        if name in on_demand and info["identity"] and info.get("settling"):
            deferred.append(name)
            notes.append(f"{name} deferred during its initial prompt")
            continue
        if name in REQUIRED_PROVIDERS or info["identity"]:
            if not info["matches_last_recorded"]:
                status = "FAIL"
                notes.append(f"{name} provider not patched (see loader log for 'setup skipped')")
    if doctor["paused_components"]:
        status = "FAIL"
        notes.append(f"paused: {', '.join(doctor['paused_components'])}")
    if doctor["architecture"]["installed_libraries"].get("mismatch"):
        status = "FAIL"
        notes.append("installed library slice mismatch")
    report.stage("live", status, {"menubar": doctor["menubar"], "providers": doctor["providers"],
                                  "paused": doctor["paused_components"], "deferred": deferred}, notes)


# ---------------------------------------------------------------- stage 4: scene audit

def accepted_flags(build: str | None) -> set[tuple[str, str, str]]:
    """Flags already present on the last verified build are not regressions."""
    if not build:
        return set()
    path = VALIDATION_DIR / build / "report.json"
    if not path.is_file():
        return set()
    scenes = json.loads(path.read_text())["stages"].get("audit", {}).get("details", {}).get("flagged_scenes", [])
    return {(s.get("client") or "", s.get("role") or "", f) for s in scenes for f in s.get("flags", [])}


def stage_audit(report: Report, *, interactive: bool) -> None:
    target = loader.scene_audit_dir()
    log_path = target / loader.AUDIT_LOG_NAME
    offset = log_path.stat().st_size if log_path.is_file() else 0
    if offset >= 8 * 1024 * 1024:
        report.stage("audit", "FAIL", {}, ["scene audit log is full; existing records retained"])
        return
    already_enabled = (target / loader.AUDIT_FLAG_NAME).is_file()
    try:
        if not already_enabled:
            loader.set_scene_audit_enabled(True, target)
        for step, _client in SCENARIOS:
            if interactive:
                input(f"  -> {step}, then press Return ")
            else:
                print(f"  -> {step}", flush=True)
        if not interactive:
            time.sleep(60)
        summary = loader.summarize_scene_audit(target, start_offset=offset)
    finally:
        if not already_enabled:
            loader.set_scene_audit_enabled(False, target)
    base_build, _ = last_verified_fingerprint()
    known = accepted_flags(base_build)
    new_flags = [
        {"client": s.get("client"), "role": s.get("role"), "flag": f}
        for s in summary["flagged_scenes"] for f in s.get("flags", [])
        if (s.get("client") or "", s.get("role") or "", f) not in known
    ]
    missing = [client for _step, client in SCENARIOS if client not in summary["clients_seen"]]
    notes: list[str] = []
    status = "PASS"
    if summary["total_records"] == 0:
        status, notes = "FAIL", ["no scene-audit records; the island hook may not be running"]
    if new_flags:
        status = "FAIL"
        notes.append(f"{len(new_flags)} new scene flags vs {base_build or 'no baseline'}")
    if missing:
        status = "WARN" if status == "PASS" else status
        notes.append(f"scenarios not observed: {', '.join(missing)}")
    report.stage("audit", status, {**summary, "new_flags": new_flags, "missing_clients": missing}, notes)


# ---------------------------------------------------------------- support commit

def apply_support(build: str) -> None:
    report_path = VALIDATION_DIR / build / "report.json"
    result = json.loads(report_path.read_text()) if report_path.is_file() else {}
    if (result.get("verdict") != "PASS" or result.get("build") != build
            or result.get("commit") != git("rev-parse", "--short", "HEAD")):
        raise SystemExit(f"No matching PASS report for {build} at this commit. Run with --live first.")
    if build in loader.SUPPORTED_BUILDS:
        raise SystemExit(f"{build} is already supported.")
    old = loader.SUPPORTED_BUILDS
    new = (*old, build)

    def quoted(builds):
        return ", ".join(f'"{b}"' for b in builds)

    def prose(builds):
        ticked = [f"`{b}`" for b in builds]
        return ", ".join(ticked[:-1]) + f", or {ticked[-1]}"

    def plain(builds):
        return ", ".join(builds[:-1]) + f", and {builds[-1]}"

    edits = (
        (LOADER_SRC, f"SUPPORTED_BUILDS = ({quoted(old)})", f"SUPPORTED_BUILDS = ({quoted(new)})"),
        (ROOT / "README.md", f"build {prose(old)}**", f"build {prose(new)}**"),
        # GUESS: the Spotlight fast-path comment is only true if test_spotlight_support passed.
        (ROOT / "src/providers/spotlight.m", f"// On {plain(old)} the", f"// On {plain(new)} the"),
    )
    pending = {}
    for path, before, after in edits:
        text = path.read_text(encoding="utf-8")
        if before not in text:
            raise SystemExit(f"{path.relative_to(ROOT)}: expected text not found: {before!r}")
        pending[path] = text.replace(before, after, 1)
    for path, updated in pending.items():
        path.write_text(updated, encoding="utf-8")
        print(f"edited {path.relative_to(ROOT)}")
    subprocess.run([sys.executable, str(ROOT / "scripts/build_installer.py")], cwd=ROOT, check=True)
    print("rebuilt install.sh")
    print("\nSuggested commit message:\n")
    print(f"Support macOS build {build}\n")
    print(f"Validated by scripts/validate_build.py (tests/validation/{build}/report.md):")
    print("preflight, full test suite with real-framework tests, live install and scene audit passed.")
    print("\nReminder: reinstall without --allow-unverified so the persisted opt-in is cleared.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--live", action="store_true", help="also reinstall and run the scene audit")
    parser.add_argument("--non-interactive", action="store_true", help="do not wait for Return between scenarios")
    parser.add_argument("--apply-support", action="store_true", help="edit the allowlist after a PASS report")
    parser.add_argument("--build", help="override the detected build (for --apply-support only)")
    args = parser.parse_args(argv)

    if args.build is not None and not args.apply_support:
        parser.error("--build is only valid with --apply-support")
    if args.live and args.apply_support:
        parser.error("--live cannot be combined with --apply-support")
    build = args.build if args.build is not None else loader.current_build()
    if not re.fullmatch(r"[0-9]+[A-Z][0-9]+[a-z]?", build):
        parser.error("Invalid macOS build identifier")
    if args.apply_support:
        apply_support(build)
        return 0

    report = Report(build)
    print(f"Validating MacIsland Notch on {build}"
          + (" (already supported)" if build in loader.SUPPORTED_BUILDS else " (candidate)"), flush=True)
    stage_preflight(report)
    stage_tests(report)
    if args.live and (report.stages["preflight"]["status"] == "FAIL"
                      or report.stages["tests"]["status"] != "PASS"):
        report.stage("live", "SKIP", {}, ["preflight failed or tests incomplete"])
    elif args.live:
        stage_live(report)
        if report.stages["live"]["status"] != "FAIL":
            stage_audit(report, interactive=not args.non_interactive)
    else:
        report.stage("live", "SKIP", {}, ["pass --live to reinstall and audit"])
    out = report.write()
    print(f"\nVerdict: {report.verdict}  ->  {out / 'report.md'}")
    return 0 if report.verdict == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
