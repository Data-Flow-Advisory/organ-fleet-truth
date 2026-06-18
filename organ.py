#!/usr/bin/env python3
"""
Fleet Truth Organ — extracted decision logic from discovery-engine.

A pure decider that classifies a single fleet worker machine's **truth** —
``contributing`` / ``idle`` / ``stalled`` / ``ghost`` — from *measured output*
and activity timestamps, never from heartbeat liveness alone. "Output is truth;
heartbeat is just a hint." It also surfaces the actionable archival gate: whether
a silent machine is a **ghost** safe to archive (stale heartbeat AND no recent
output AND not on the protect-list).

This is the pure core of discovery-engine's ``app/services/fleet_truth.py``
(``classify_machine`` for the WorkerMachine path + the ``find_ghost_machines``
archival gate). The impure parts are the spine's job:
  * fetching the measurement atoms from the DB — the freshest completed
    ``LocalCronWorkItem`` and the freshest ``ApiCall`` (provider
    ``anthropic_local``), the 7-day output count, the 4h token burn, the
    claimed-but-open items — the organ is *handed* these in ``state.machine``,
  * running ``unscoped()`` and reading the wall clock — ``now`` is passed in
    ``state`` (or derived deterministically from the freshest timestamp),
  * actually archiving the ghost rows — the organ only *advises*.

Two pure decisions from the source are reproduced here, and the source's own
divergence between them is preserved faithfully:

  1. ``status`` — ``classify_machine``'s observability label. A machine with NO
     heartbeat at all (``last_seen_at`` absent) and no recent output falls to
     ``idle`` here, exactly as the source's ``else`` branch does
     (``is_heartbeat_old`` is False when ``heartbeat_age`` is None).

  2. ``archive_candidate`` — ``find_ghost_machines``'s archival gate, which DOES
     treat an absent heartbeat as a ghost candidate (``last_seen_at IS NULL OR
     last_seen_at < cutoff``). So a never-heartbeated machine can read
     ``status="idle"`` yet ``archive_candidate=true`` — that divergence is in the
     source and is reproduced, not papered over.

Contract (see CONTRACT.md):
  INPUT state: {
    "now": "2026-06-11T12:00:00Z" | null,   # reference clock (optional; when
                                            # absent, anchored deterministically
                                            # to the machine's freshest timestamp)
    "machine": {
      "machine_id": 7,                       # informational
      "mac_address": "92:00:08:05:b6:82",   # used for protect-list match
      "machine_type": "cloud_routine" | null,# physical machines are null/other
      "account_id": 18 | null,               # used for protect-list match
      "last_output_at": "2026-06-11T11:55:00Z" | null,  # freshest of {last
                                            # completed item, last anthropic_local
                                            # ApiCall} — the spine unifies them
      "last_seen_at": "2026-06-11T11:59:00Z" | null,    # last heartbeat
      "output_count_7d": 42,                 # informational pass-through
      "burn_tokens_4h": 1500000,             # informational pass-through
      "active_items": [18405]                # claimed-but-open item ids (info)
    }
  }

  INPUT context (all optional — organ works with context absent): {
    "output_window_hours": 2,         # "recent output" recency for contributing
    "heartbeat_fresh_minutes": 10,    # heartbeat younger than this == "fresh"
    "stalled_min_minutes": 10,        # was-live-went-quiet lower bound
    "stalled_max_minutes": 60,        # ...upper bound
    "ghost_window_days": 3,           # heartbeat older than this == ghost-stale
    "ghost_output_window_days": 3,    # no output within this == ghost-eligible
    "protect_account_ids": [2, 18],   # never archive machines on these accounts
    "protect_macs": ["92:00:07:f8:f2:47", "92:00:08:05:b6:82"]
  }

  OUTPUT: {
    "output": {
      "status": "contributing"|"idle"|"stalled"|"ghost"|"unknown",
      "is_contributing": bool,
      "has_recent_output": bool,
      "heartbeat_age_s": float | null,
      "output_age_s": float | null,
      "archive_candidate": bool,        # ghost-eligible AND not protected
      "protected": bool,
      "recommendation": str,            # none/feed/investigate/archive_candidate/
                                        # hold_protected/unknown
      "machine_id": int | null,
      "mac_address": str | null,
      "checked_at": str | null
    },
    "rationale": str,
    "self_metric": {
      "confidence": float,
      "decision_path": str,
      "status": str,
      "archive_candidate": bool
    }
  }

The organ is pure: all inputs via JSON, no DB/network/clock calls, deterministic,
fail-safe to the conservative verdict (``status="unknown"``,
``archive_candidate=False``, low confidence) on malformed or empty ``state`` — it
never returns a confident-wrong "archive this machine". Stdlib-only.
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta, timezone

# Defaults mirror discovery-engine's fleet_truth.py constants exactly:
#   OUTPUT_WINDOW_2H, HEARTBEAT_FRESH_WINDOW (10m), STALLED_WINDOW_MIN/MAX
#   (10m/60m), GHOST_WINDOW (3d), GHOST_OUTPUT_WINDOW_DAYS (3),
#   PROTECT_ACCOUNT_IDS ([2, 18]), PROTECT_MACS.
_DEFAULT_OUTPUT_WINDOW_HOURS = 2.0
_DEFAULT_HEARTBEAT_FRESH_MIN = 10.0
_DEFAULT_STALLED_MIN_MIN = 10.0
_DEFAULT_STALLED_MAX_MIN = 60.0
_DEFAULT_GHOST_WINDOW_DAYS = 3.0
_DEFAULT_GHOST_OUTPUT_WINDOW_DAYS = 3.0
_DEFAULT_PROTECT_ACCOUNT_IDS = [2, 18]
_DEFAULT_PROTECT_MACS = ["92:00:07:f8:f2:47", "92:00:08:05:b6:82"]


def _parse_iso(value) -> datetime | None:
    """Parse an ISO-8601 timestamp ('...Z' or '+00:00') to a datetime, or None
    on missing/malformed input. Naive and aware datetimes are normalised to
    naive (the source stores naive UTC via app._time.utcnow_naive)."""
    if not value or not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is not None:
        # Normalise to naive UTC so subtraction with a naive `now` never raises.
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _num(value, default: float) -> float:
    """Coerce a context value to float, falling back to ``default`` on
    None/garbage. Mirrors the try/except float() pattern in the source."""
    try:
        if value is None:
            return float(default)
        return float(value)
    except (TypeError, ValueError):
        return float(default)


def _id_set(value, default: list):
    """Coerce a protect-list to a set, falling back to ``default``. Items that
    cannot be normalised are kept as-is so a stray type never crashes."""
    if value is None:
        return set(default)
    if isinstance(value, (list, tuple, set, frozenset)):
        return set(value)
    return set(default)


def _age_seconds(ts: datetime | None, now: datetime) -> float | None:
    """Seconds between ``ts`` and ``now`` (>= 0). None if ts is None. Negative
    deltas (ts in the future / clock skew) are clamped to 0."""
    if ts is None:
        return None
    return max(0.0, (now - ts).total_seconds())


# The fields of the FleetMachineTruth verdict (see ports.json / types.json). The
# organ has always written these flat under `output`; the connection standard
# (CONNECTORS.md) additionally exposes them as ONE typed output port so a
# downstream organ can wire to the whole verdict by type, not by hand.
_VERDICT_KEYS = (
    "status", "is_contributing", "has_recent_output", "heartbeat_age_s",
    "output_age_s", "archive_candidate", "protected", "recommendation",
    "machine_id", "mac_address", "checked_at",
)


def _attach_machine_truth(result: dict) -> dict:
    """Additively expose the verdict as a single typed ``machine_truth`` output
    port (FleetMachineTruth), beside the flat back-compat keys. The payload that
    flows on that wire is the verdict object — so the port type is an object
    schema, matching the substrate's per-edge type check. Purely additive: the
    historical flat keys are untouched, so existing consumers/tests still pass."""
    out = result.get("output")
    if isinstance(out, dict):
        out["machine_truth"] = {k: out.get(k) for k in _VERDICT_KEYS}
    return result


def decide(state: dict, context: dict | None = None) -> dict:
    """Classify a single fleet machine's truth from handed-in measurement atoms.

    Pure, deterministic, fail-safe to ``status="unknown"`` /
    ``archive_candidate=False`` (never a confident-wrong "archive")."""
    context = context or {}

    try:
        output_window = timedelta(hours=_num(context.get("output_window_hours"), _DEFAULT_OUTPUT_WINDOW_HOURS))
        fresh_window = timedelta(minutes=_num(context.get("heartbeat_fresh_minutes"), _DEFAULT_HEARTBEAT_FRESH_MIN))
        stalled_min = timedelta(minutes=_num(context.get("stalled_min_minutes"), _DEFAULT_STALLED_MIN_MIN))
        stalled_max = timedelta(minutes=_num(context.get("stalled_max_minutes"), _DEFAULT_STALLED_MAX_MIN))
        ghost_window = timedelta(days=_num(context.get("ghost_window_days"), _DEFAULT_GHOST_WINDOW_DAYS))
        ghost_output_window = timedelta(days=_num(context.get("ghost_output_window_days"), _DEFAULT_GHOST_OUTPUT_WINDOW_DAYS))
        protect_account_ids = _id_set(context.get("protect_account_ids"), _DEFAULT_PROTECT_ACCOUNT_IDS)
        protect_macs = _id_set(context.get("protect_macs"), _DEFAULT_PROTECT_MACS)

        if not isinstance(state, dict) or not state:
            return _unknown("No state supplied — cannot classify a machine; "
                            "holding (no archive signal).", "empty_state")

        machine = state.get("machine")
        if not isinstance(machine, dict) or not machine:
            return _unknown("No machine in state — nothing to classify; holding "
                            "(no archive signal).", "no_machine")

        machine_id = machine.get("machine_id")
        mac_address = machine.get("mac_address")
        machine_type = machine.get("machine_type")
        account_id = machine.get("account_id")

        last_output_at = _parse_iso(machine.get("last_output_at"))
        last_seen_at = _parse_iso(machine.get("last_seen_at"))

        # Resolve the reference clock. The organ never reads the wall clock; the
        # spine passes state.now. For determinism without it, anchor to the
        # machine's freshest known timestamp.
        now = _parse_iso(state.get("now"))
        if now is None:
            candidates = [t for t in (last_output_at, last_seen_at) if t is not None]
            now = max(candidates) if candidates else None
        if now is None:
            # No timestamps at all: we know nothing about activity. The source's
            # find_ghost_machines would still treat last_seen_at=NULL as a ghost
            # candidate, but with no clock we cannot prove the no-output window —
            # fail safe and refuse to archive.
            return _unknown("No timestamps and no clock — cannot anchor any "
                            "window; holding (no archive signal).", "no_anchor",
                            machine_id=machine_id, mac_address=mac_address)

        heartbeat_age = _age_seconds(last_seen_at, now)
        output_age = _age_seconds(last_output_at, now)

        # --- classify_machine status (observability label) -------------------
        has_recent_output = (
            last_output_at is not None and last_output_at >= now - output_window
        )
        is_heartbeat_fresh = last_seen_at is not None and (now - last_seen_at) < fresh_window
        is_heartbeat_stalled = (
            last_seen_at is not None and stalled_min <= (now - last_seen_at) <= stalled_max
        )
        is_heartbeat_old = last_seen_at is not None and (now - last_seen_at) > ghost_window

        if has_recent_output:
            status, is_contributing = "contributing", True
        elif is_heartbeat_fresh and not has_recent_output:
            status, is_contributing = "idle", False
        elif is_heartbeat_stalled:
            status, is_contributing = "stalled", False
        elif machine_type == "cloud_routine" and is_heartbeat_old and not has_recent_output:
            status, is_contributing = "ghost", False
        else:
            # Faithful to the source else branch: an absent heartbeat means
            # is_heartbeat_old is False -> "idle", NOT ghost.
            status = "ghost" if is_heartbeat_old else "idle"
            is_contributing = False

        # --- find_ghost_machines archival gate (actionable) ------------------
        # Heartbeat stale: never heartbeated OR older than the ghost window.
        heartbeat_stale = last_seen_at is None or last_seen_at < now - ghost_window
        # No output within the ghost-output window (source counts anthropic_local
        # ApiCalls; here last_output_at unifies item + api-call freshness).
        output_in_ghost_window = (
            last_output_at is not None and last_output_at >= now - ghost_output_window
        )
        protected = (account_id in protect_account_ids) or (mac_address in protect_macs)
        ghost_eligible = heartbeat_stale and not output_in_ghost_window
        archive_candidate = ghost_eligible and not protected

        # --- recommendation --------------------------------------------------
        if archive_candidate:
            recommendation, decision_path, confidence = "archive_candidate", "archive_candidate", 1.0
        elif ghost_eligible and protected:
            recommendation, decision_path, confidence = "hold_protected", "protected", 1.0
        elif status == "contributing":
            recommendation, decision_path, confidence = "none", "contributing", 1.0
        elif status == "stalled":
            recommendation, decision_path, confidence = "investigate", "stalled", 1.0
        elif status == "ghost":
            # ghost status but not archive-eligible (e.g. protected handled above,
            # or fresh-enough output kept it out of the gate)
            recommendation, decision_path, confidence = "investigate", "ghost", 0.9
        else:  # idle
            recommendation, decision_path, confidence = "feed", "idle", 1.0

        rationale = _rationale(
            status=status, recommendation=recommendation, mac=mac_address,
            machine_type=machine_type, has_recent_output=has_recent_output,
            heartbeat_age=heartbeat_age, output_age=output_age,
            archive_candidate=archive_candidate, protected=protected,
            ghost_eligible=ghost_eligible,
        )

        return _attach_machine_truth({
            "output": {
                "status": status,
                "is_contributing": is_contributing,
                "has_recent_output": has_recent_output,
                "heartbeat_age_s": round(heartbeat_age, 1) if heartbeat_age is not None else None,
                "output_age_s": round(output_age, 1) if output_age is not None else None,
                "archive_candidate": archive_candidate,
                "protected": protected,
                "recommendation": recommendation,
                "machine_id": machine_id,
                "mac_address": mac_address,
                "checked_at": now.isoformat(),
            },
            "rationale": rationale,
            "self_metric": {
                "confidence": confidence,
                "decision_path": decision_path,
                "status": status,
                "archive_candidate": archive_candidate,
            },
        })
    except Exception as e:  # noqa: BLE001 — fail-safe to the conservative verdict
        return _unknown(f"Organ error ({e}) — failing safe to no archive signal.",
                        "decision_error", confidence=0.0)


def _rationale(*, status, recommendation, mac, machine_type, has_recent_output,
               heartbeat_age, output_age, archive_candidate, protected,
               ghost_eligible) -> str:
    who = mac or "machine"
    hb = f"{heartbeat_age / 3600:.1f}h ago" if heartbeat_age is not None else "never"
    op = f"{output_age / 3600:.1f}h ago" if output_age is not None else "never"
    if archive_candidate:
        return (f"{who} is a GHOST safe to archive: heartbeat {hb}, last output "
                f"{op}, not on the protect-list. Output is truth — no measured "
                "work means it is contributing nothing.")
    if ghost_eligible and protected:
        return (f"{who} looks like a ghost (heartbeat {hb}, last output {op}) but "
                "is PROTECTED — hold, do not archive.")
    if status == "contributing":
        return (f"{who} is CONTRIBUTING: produced output {op} (within the recency "
                "window). Healthy — no action.")
    if status == "stalled":
        return (f"{who} is STALLED: was live but heartbeat went quiet {hb} with no "
                "recent output — investigate.")
    if status == "ghost":
        return (f"{who} reads GHOST (heartbeat {hb}, output {op}) but is not "
                "archive-eligible — investigate.")
    return (f"{who} is IDLE: heartbeat fresh ({hb}) but no output {op} — fed "
            f"nothing to do. {'(' + (machine_type or 'physical') + ')'} Feed it work.")


def _unknown(rationale: str, decision_path: str, *, confidence: float = 0.3,
             machine_id=None, mac_address=None) -> dict:
    """Conservative no-verdict result: status unknown, NEVER archive."""
    return _attach_machine_truth({
        "output": {
            "status": "unknown",
            "is_contributing": False,
            "has_recent_output": False,
            "heartbeat_age_s": None,
            "output_age_s": None,
            "archive_candidate": False,
            "protected": False,
            "recommendation": "unknown",
            "machine_id": machine_id,
            "mac_address": mac_address,
            "checked_at": None,
        },
        "rationale": rationale,
        "self_metric": {
            "confidence": confidence,
            "decision_path": decision_path,
            "status": "unknown",
            "archive_candidate": False,
        },
    })


def main() -> int:
    path = os.environ.get("ORGAN_INPUT")
    raw = open(path).read() if path else sys.stdin.read()
    try:
        payload = json.loads(raw)
        state = payload["state"]
    except Exception as e:
        print(json.dumps({"error": f"invalid input: {e}"}), file=sys.stderr)
        return 1
    print(json.dumps(decide(state, payload.get("context")), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
