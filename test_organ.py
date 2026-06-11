"""Tests for the fleet-truth organ. Vanilla pytest, stdlib only."""
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

ORGAN = Path(__file__).parent / "organ.py"
_spec = importlib.util.spec_from_file_location("fleet_truth_organ", ORGAN)
organ = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(organ)


# --------------------------------------------------------------------------- #
# helpers                                                                      #
# --------------------------------------------------------------------------- #

NOW = "2026-06-11T12:00:00Z"


def _machine(**overrides) -> dict:
    base = {
        "machine_id": 7,
        "mac_address": "aa:bb:cc:dd:ee:ff",
        "machine_type": None,
        "account_id": 22,
        "last_output_at": None,
        "last_seen_at": None,
        "output_count_7d": 0,
        "burn_tokens_4h": 0,
        "active_items": [],
    }
    base.update(overrides)
    return base


def _state(now=NOW, **machine_overrides) -> dict:
    return {"now": now, "machine": _machine(**machine_overrides)}


# --------------------------------------------------------------------------- #
# conservative / skip paths                                                    #
# --------------------------------------------------------------------------- #

def test_empty_state_is_unknown_no_archive():
    r = organ.decide({})
    assert r["output"]["status"] == "unknown"
    assert r["output"]["archive_candidate"] is False
    assert r["output"]["recommendation"] == "unknown"
    assert r["self_metric"]["confidence"] <= 0.5


def test_none_state_is_unknown():
    r = organ.decide(None)
    assert r["output"]["status"] == "unknown"
    assert r["output"]["archive_candidate"] is False
    assert r["self_metric"]["decision_path"] == "empty_state"


def test_no_machine_key_is_unknown():
    r = organ.decide({"now": NOW})
    assert r["output"]["status"] == "unknown"
    assert r["self_metric"]["decision_path"] == "no_machine"
    assert r["output"]["archive_candidate"] is False


def test_no_timestamps_and_no_clock_holds():
    # machine with no last_output_at, no last_seen_at, and no state.now ->
    # cannot anchor -> conservative, never archive.
    r = organ.decide({"machine": _machine()})
    assert r["output"]["status"] == "unknown"
    assert r["self_metric"]["decision_path"] == "no_anchor"
    assert r["output"]["archive_candidate"] is False


def test_garbage_machine_type_does_not_crash():
    r = organ.decide({"machine": "nope"})
    assert r["output"]["status"] == "unknown"
    assert r["self_metric"]["decision_path"] == "no_machine"


# --------------------------------------------------------------------------- #
# contributing                                                                 #
# --------------------------------------------------------------------------- #

def test_recent_output_is_contributing():
    r = organ.decide(_state(
        last_output_at="2026-06-11T11:30:00Z",   # 30m ago, within 2h
        last_seen_at="2026-06-11T11:59:00Z",
    ))
    assert r["output"]["status"] == "contributing"
    assert r["output"]["is_contributing"] is True
    assert r["output"]["has_recent_output"] is True
    assert r["output"]["recommendation"] == "none"
    assert r["self_metric"]["confidence"] == 1.0


def test_contributing_beats_stale_heartbeat():
    # Output is truth: recent output wins even if heartbeat is old.
    r = organ.decide(_state(
        last_output_at="2026-06-11T11:30:00Z",   # 30m ago
        last_seen_at="2026-06-01T00:00:00Z",     # 10 days ago
    ))
    assert r["output"]["status"] == "contributing"
    assert r["output"]["archive_candidate"] is False


def test_output_just_outside_window_is_not_contributing():
    r = organ.decide(_state(
        last_output_at="2026-06-11T09:30:00Z",   # 2.5h ago, outside 2h window
        last_seen_at="2026-06-11T11:59:00Z",     # fresh heartbeat
    ))
    assert r["output"]["status"] == "idle"
    assert r["output"]["has_recent_output"] is False


# --------------------------------------------------------------------------- #
# idle                                                                         #
# --------------------------------------------------------------------------- #

def test_fresh_heartbeat_no_output_is_idle():
    r = organ.decide(_state(
        last_output_at=None,
        last_seen_at="2026-06-11T11:55:00Z",     # 5m ago, fresh
    ))
    assert r["output"]["status"] == "idle"
    assert r["output"]["recommendation"] == "feed"


def test_never_heartbeated_no_output_is_idle_not_ghost_status():
    # Faithful to source: absent heartbeat -> is_heartbeat_old False -> "idle".
    r = organ.decide(_state(
        now=NOW,
        last_output_at="2026-06-11T11:00:00Z",   # gives an anchor; 1h ago but...
        last_seen_at=None,
    ))
    # 1h-old output is within the 2h window -> contributing actually. Use older:
    r = organ.decide(_state(
        now=NOW,
        last_output_at="2026-06-11T08:00:00Z",   # 4h ago, outside output window
        last_seen_at=None,                        # never heartbeated
    ))
    assert r["output"]["status"] == "idle"


# --------------------------------------------------------------------------- #
# stalled                                                                      #
# --------------------------------------------------------------------------- #

def test_heartbeat_quiet_30m_is_stalled():
    r = organ.decide(_state(
        last_output_at=None,
        last_seen_at="2026-06-11T11:30:00Z",     # 30m ago -> 10-60m band
    ))
    assert r["output"]["status"] == "stalled"
    assert r["output"]["recommendation"] == "investigate"


def test_stalled_boundary_lower():
    r = organ.decide(_state(
        last_seen_at="2026-06-11T11:50:00Z",     # exactly 10m -> stalled (>=)
    ))
    assert r["output"]["status"] == "stalled"


def test_stalled_boundary_just_inside_fresh():
    r = organ.decide(_state(
        last_seen_at="2026-06-11T11:50:01Z",     # 9m59s -> fresh -> idle
    ))
    assert r["output"]["status"] == "idle"


# --------------------------------------------------------------------------- #
# ghost / archive_candidate                                                    #
# --------------------------------------------------------------------------- #

def test_cloud_routine_old_heartbeat_is_ghost_and_archivable():
    r = organ.decide(_state(
        machine_type="cloud_routine",
        last_output_at=None,
        last_seen_at="2026-06-05T00:00:00Z",     # ~6.5 days ago, > 3d ghost window
        account_id=99,                            # not protected
    ))
    assert r["output"]["status"] == "ghost"
    assert r["output"]["archive_candidate"] is True
    assert r["output"]["recommendation"] == "archive_candidate"


def test_physical_old_heartbeat_is_ghost_via_else_branch():
    r = organ.decide(_state(
        machine_type=None,
        last_output_at=None,
        last_seen_at="2026-06-05T00:00:00Z",     # > 3d
        account_id=99,
    ))
    # else-branch: is_heartbeat_old True -> ghost
    assert r["output"]["status"] == "ghost"
    assert r["output"]["archive_candidate"] is True


def test_never_heartbeated_with_old_output_is_archive_candidate():
    # The source divergence: status="idle" (absent heartbeat) BUT
    # find_ghost_machines treats last_seen_at=NULL as a ghost candidate.
    r = organ.decide(_state(
        now=NOW,
        last_output_at="2026-06-01T00:00:00Z",   # 10 days ago, outside ghost win
        last_seen_at=None,                        # never heartbeated
        account_id=99,
    ))
    assert r["output"]["status"] == "idle"          # classify_machine label
    assert r["output"]["archive_candidate"] is True  # find_ghost_machines gate
    assert r["output"]["recommendation"] == "archive_candidate"


def test_protected_account_is_held_not_archived():
    r = organ.decide(_state(
        machine_type="cloud_routine",
        last_output_at=None,
        last_seen_at="2026-06-05T00:00:00Z",
        account_id=18,                            # protected by default
    ))
    assert r["output"]["protected"] is True
    assert r["output"]["archive_candidate"] is False
    assert r["output"]["recommendation"] == "hold_protected"


def test_protected_mac_is_held():
    r = organ.decide(_state(
        machine_type="cloud_routine",
        mac_address="92:00:08:05:b6:82",          # protected by default
        last_output_at=None,
        last_seen_at="2026-06-05T00:00:00Z",
        account_id=99,
    ))
    assert r["output"]["protected"] is True
    assert r["output"]["archive_candidate"] is False


def test_ghost_with_recent_output_is_not_archivable():
    # Stale heartbeat but produced output within the ghost-output window -> safe.
    r = organ.decide(_state(
        machine_type="cloud_routine",
        last_output_at="2026-06-10T12:00:00Z",   # 1 day ago, within 3d ghost win
        last_seen_at="2026-06-05T00:00:00Z",     # heartbeat > 3d
        account_id=99,
    ))
    assert r["output"]["archive_candidate"] is False


# --------------------------------------------------------------------------- #
# context overrides                                                            #
# --------------------------------------------------------------------------- #

def test_custom_protect_list():
    r = organ.decide(
        _state(
            machine_type="cloud_routine",
            last_output_at=None,
            last_seen_at="2026-06-05T00:00:00Z",
            account_id=42,
        ),
        {"protect_account_ids": [42]},
    )
    assert r["output"]["protected"] is True
    assert r["output"]["archive_candidate"] is False


def test_custom_ghost_window_widens():
    # With a 30-day ghost window, a 6-day-old heartbeat is no longer stale.
    r = organ.decide(
        _state(
            machine_type="cloud_routine",
            last_output_at=None,
            last_seen_at="2026-06-05T00:00:00Z",
            account_id=99,
        ),
        {"ghost_window_days": 30},
    )
    assert r["output"]["archive_candidate"] is False
    assert r["output"]["status"] != "ghost"


def test_context_absent_uses_defaults():
    r = organ.decide({"now": NOW, "machine": _machine(
        last_output_at="2026-06-11T11:30:00Z", last_seen_at="2026-06-11T11:59:00Z")})
    assert r["output"]["status"] == "contributing"


# --------------------------------------------------------------------------- #
# determinism / clock anchoring                                                #
# --------------------------------------------------------------------------- #

def test_now_absent_anchors_to_freshest_timestamp():
    # Without now, anchor to max(last_output_at, last_seen_at). Here heartbeat
    # is the freshest, so heartbeat_age == 0 -> fresh -> idle (no recent output).
    r = organ.decide({"machine": _machine(
        last_output_at="2026-06-11T08:00:00Z",
        last_seen_at="2026-06-11T12:00:00Z",
    )})
    assert r["output"]["status"] == "idle"
    assert r["output"]["heartbeat_age_s"] == 0.0


def test_deterministic_same_input_same_output():
    s = _state(last_output_at="2026-06-11T11:30:00Z", last_seen_at="2026-06-11T11:59:00Z")
    assert organ.decide(s) == organ.decide(s)


def test_naive_and_aware_timestamps_equivalent():
    aware = organ.decide(_state(last_output_at="2026-06-11T11:30:00Z",
                                last_seen_at="2026-06-11T11:59:00Z"))
    naive = organ.decide({"now": "2026-06-11T12:00:00",
                          "machine": _machine(last_output_at="2026-06-11T11:30:00",
                                              last_seen_at="2026-06-11T11:59:00")})
    assert aware["output"]["status"] == naive["output"]["status"] == "contributing"


def test_future_output_clamps_age_to_zero():
    r = organ.decide(_state(
        last_output_at="2026-06-11T13:00:00Z",   # 1h in the future vs now
        last_seen_at="2026-06-11T11:59:00Z",
    ))
    assert r["output"]["output_age_s"] == 0.0
    assert r["output"]["status"] == "contributing"


# --------------------------------------------------------------------------- #
# shape contract                                                               #
# --------------------------------------------------------------------------- #

def test_output_shape_keys():
    r = organ.decide(_state(last_output_at="2026-06-11T11:30:00Z",
                            last_seen_at="2026-06-11T11:59:00Z"))
    assert set(r.keys()) == {"output", "rationale", "self_metric"}
    for k in ("status", "is_contributing", "has_recent_output", "heartbeat_age_s",
              "output_age_s", "archive_candidate", "protected", "recommendation",
              "machine_id", "mac_address", "checked_at"):
        assert k in r["output"]
    assert "confidence" in r["self_metric"]
    assert isinstance(r["rationale"], str) and r["rationale"]


def test_confidence_in_range():
    for s in (_state(last_output_at="2026-06-11T11:30:00Z", last_seen_at="2026-06-11T11:59:00Z"),
              {}, {"machine": _machine()}):
        c = organ.decide(s)["self_metric"]["confidence"]
        assert 0.0 <= c <= 1.0


# --------------------------------------------------------------------------- #
# CLI / contract entrypoint                                                    #
# --------------------------------------------------------------------------- #

def test_cli_reads_stdin():
    payload = json.dumps(_state(last_output_at="2026-06-11T11:30:00Z",
                                last_seen_at="2026-06-11T11:59:00Z"))
    # CLI wraps state under {"state": ...}
    wrapped = json.dumps({"state": json.loads(payload)})
    out = subprocess.run([sys.executable, str(ORGAN)], input=wrapped,
                         capture_output=True, text=True)
    assert out.returncode == 0
    parsed = json.loads(out.stdout)
    assert parsed["output"]["status"] == "contributing"


def test_cli_invalid_input_exits_nonzero():
    out = subprocess.run([sys.executable, str(ORGAN)], input="not json",
                         capture_output=True, text=True)
    assert out.returncode == 1


def test_all_samples_run_clean():
    samples = sorted((Path(__file__).parent / "samples").glob("*.json"))
    assert samples, "no samples committed"
    for s in samples:
        payload = json.loads(s.read_text())
        r = organ.decide(payload["state"], payload.get("context"))
        assert set(r.keys()) == {"output", "rationale", "self_metric"}
        assert r["output"]["status"] in {"contributing", "idle", "stalled", "ghost", "unknown"}


# --------------------------------------------------------------------------- #
# sample conformance — PIN each committed sample to its exact verdict so a      #
# verdict flip can never slip past green CI (the shadow-run Action only prints) #
# --------------------------------------------------------------------------- #

# filename (without .json) -> the verdict atoms that MUST hold for that sample.
# Covers all four live statuses (contributing/idle/stalled/ghost) plus the
# protect-list hold and the archival gate.
_SAMPLE_EXPECTATIONS = {
    "contributing": {
        "status": "contributing",
        "is_contributing": True,
        "archive_candidate": False,
        "protected": True,          # mac is on the default protect-list
        "recommendation": "none",
        "decision_path": "contributing",
        "confidence": 1.0,
    },
    "idle_feed": {
        "status": "idle",
        "is_contributing": False,
        "archive_candidate": False,
        "protected": False,
        "recommendation": "feed",
        "decision_path": "idle",
        "confidence": 1.0,
    },
    "stalled_investigate": {
        "status": "stalled",
        "is_contributing": False,
        "archive_candidate": False,
        "protected": False,
        "recommendation": "investigate",
        "decision_path": "stalled",
        "confidence": 1.0,
    },
    "ghost_archive_candidate": {
        "status": "ghost",
        "is_contributing": False,
        "archive_candidate": True,
        "protected": False,
        "recommendation": "archive_candidate",
        "decision_path": "archive_candidate",
        "confidence": 1.0,
    },
}


def test_samples_conform_to_pinned_verdicts():
    """Every committed sample produces its pinned verdict — guards against a
    silent decision flip that the shape-only check above would miss."""
    sample_dir = Path(__file__).parent / "samples"
    for name, expected in _SAMPLE_EXPECTATIONS.items():
        payload = json.loads((sample_dir / f"{name}.json").read_text())
        r = organ.decide(payload["state"], payload.get("context"))
        out, sm = r["output"], r["self_metric"]
        assert out["status"] == expected["status"], name
        assert out["is_contributing"] == expected["is_contributing"], name
        assert out["archive_candidate"] == expected["archive_candidate"], name
        assert out["protected"] == expected["protected"], name
        assert out["recommendation"] == expected["recommendation"], name
        assert sm["decision_path"] == expected["decision_path"], name
        assert sm["confidence"] == expected["confidence"], name
        # self_metric must agree with output on the load-bearing atoms.
        assert sm["status"] == out["status"], name
        assert sm["archive_candidate"] == out["archive_candidate"], name


def test_sample_expectations_match_disk_exactly():
    """Set-equality drift guard: the pinned-expectations map and the committed
    samples/ directory must stay in lock-step. A new sample with no pinned
    verdict (or a deleted sample) fails here instead of silently going
    unchecked."""
    on_disk = {p.stem for p in (Path(__file__).parent / "samples").glob("*.json")}
    pinned = set(_SAMPLE_EXPECTATIONS)
    assert on_disk == pinned, (
        f"samples on disk {on_disk} disagree with pinned expectations {pinned}"
    )
