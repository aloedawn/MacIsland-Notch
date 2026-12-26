"""Scene diagnostics shared by the loader, reports and the build validator."""

import json
import os
from pathlib import Path

AUDIT_FLAG_NAME = "scene-audit.enabled"
AUDIT_LOG_NAME = "scene-audit.jsonl"
DEFAULT_NOTCH_CLEARANCE = 12.0
TARGET_EXPANDED_WING_CONTENT = 52.0
AIRDROP_CARD_WIDTH = 274.0
AIRDROP_SHOULDER_SPAN = 54.0
AIRDROP_OBSTRUCTION_CLEARANCE = 16.0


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


def _usable_wing(width, obstruction_width, side_margin):
    """Content width left beside the notch, or None when it cannot be computed."""
    if width is None or obstruction_width is None or width < obstruction_width:
        return None
    return round((width - obstruction_width) / 2.0 - side_margin - DEFAULT_NOTCH_CLEARANCE, 2)


def _activity_usable_wing(metrics):
    if not isinstance(metrics, dict):
        return None
    max_w = _audit_float(metrics.get("expandedMaxWidth"))
    scale = _audit_float(metrics.get("expandedScale")) or 1.0
    obs_w = _audit_float((metrics.get("obstructionSize") or {}).get("w"))
    if max_w is None or obs_w is None or max_w < obs_w:
        return None
    return round(((max_w - obs_w) / 2.0 - 20.0) * scale, 2)


def _is_starved(wing):
    return wing is not None and wing < TARGET_EXPANDED_WING_CONTENT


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

    side_margin = max(lead, trail)
    usable_wing = _usable_wing(proposal_w, obs_w, side_margin)
    min_usable_wing = _usable_wing(min_w, obs_w, side_margin)
    activity_usable_wing = _activity_usable_wing(patched.get("activityMetrics"))

    flags = []
    family = record.get("family")
    mode = record.get("layoutMode")
    # An element's expanded platter still sitting beside the notch, not below it.
    notched_platter = family == "elementView" and role == "expanded_platter" and short_h == 0
    expanded_platter = notched_platter and (mode == "expanded" or extends_below)
    if role == "minimal_detached" and has_no_obstruction and patched.get("applied"):
        flags.append("DETACHED_NO_OBSTRUCTION_PATCHED")
    if role in ("compact_leading", "compact_trailing") and native.get("obstructionSpace") is None and intersects:
        flags.append("COMPACT_TRANSITION_MARGIN_JITTER")
    if short_h > 0:
        flags.append("DROPPED_BELOW_NOTCH")
    if intersects and extends_below and short_h == 0 and notch_h is not None and top < notch_h:
        flags.append("TOP_MARGIN_COLLISION")
    if expanded_platter and _is_starved(activity_usable_wing):
        flags.append("ACTIVITY_METRICS_STARVED")
    if is_airdrop:
        if expanded_platter:
            airdrop_floor = max(AIRDROP_CARD_WIDTH, (notch_w or 0.0) + AIRDROP_SHOULDER_SPAN)
            if min_w is not None and min_w > airdrop_floor + 16.0:
                flags.append("AIRDROP_DEAD_WINGS")
            if notch_h is not None and (pub_obs_h is None or pub_obs_h < notch_h + AIRDROP_OBSTRUCTION_CLEARANCE):
                flags.append("AIRDROP_NOTCH_CLIP")
    else:
        if expanded_platter and _is_starved(min_usable_wing):
            flags.append("MIN_WING_STARVED")
        if notched_platter and mode in (None, "expanded") and extends_below and _is_starved(usable_wing):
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


def summarize_audit_log(log_path, analyze=_analyze_audit_record, *, start_offset=0):
    """Keep a representative bad frame and every failure observed per scene."""
    groups = {}
    events = []
    total = 0
    try:
        stream = Path(log_path).open("rb")
    except FileNotFoundError:
        return {"total_records": 0, "scene_groups": [], "short_host_events": []}
    with stream:
        stream.seek(start_offset)
        for line in stream:
            try:
                rec = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if not isinstance(rec, dict):
                continue
            total += 1
            if rec.get("event") == "short_host":
                events.append(rec)
            if rec.get("event") != "scene_settings":
                continue
            item = analyze(rec)
            key = json.dumps([item[k] for k in ("client", "elementKind", "role", "layoutMode", "family")],
                             sort_keys=True)
            prior = groups.get(key)
            if prior and prior["flags"] != ["OK"]:
                if item["flags"] == ["OK"]:
                    continue
                item["flags"] = list(dict.fromkeys(prior["flags"] + item["flags"]))
            groups[key] = item
    return {"total_records": total, "scene_groups": list(groups.values()), "short_host_events": events}


def summarize_scene_audit(audit_dir=None, *, start_offset=0):
    target_dir = scene_audit_dir() if audit_dir is None else Path(audit_dir)
    path = target_dir / AUDIT_LOG_NAME
    try:
        summary = summarize_audit_log(path, start_offset=start_offset)
    except OSError as exc:
        return {"enabled": (target_dir / AUDIT_FLAG_NAME).is_file(), "log_exists": path.is_file(),
                "log_path": str(path), "total_records": 0, "scene_group_count": 0,
                "clients_seen": [], "flagged_scenes": [], "short_host_events": 0, "error": str(exc)}
    groups = summary["scene_groups"]
    clients = {s["client"] for s in groups if isinstance(s["client"], str) and s["client"]}
    return {
        "enabled": (target_dir / AUDIT_FLAG_NAME).is_file(),
        "log_exists": path.is_file(),
        "log_path": str(path),
        "total_records": summary["total_records"],
        "scene_group_count": len(groups),
        "clients_seen": sorted(clients),
        "flagged_scenes": [s for s in groups if s["flags"] != ["OK"]],
        "short_host_events": len(summary["short_host_events"]),
    }
