"""Tests for the connection-standard ports manifest (CONNECTORS.md).

Mirrors what the conformance Action's port step asserts, so a broken ports.json
fails the test suite locally too. Vanilla pytest, stdlib only."""
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).parent
PORTS = HERE / "ports.json"
TYPES = HERE / "types.json"
SAMPLES = HERE / "samples"

_spec = importlib.util.spec_from_file_location("fleet_truth_organ", HERE / "organ.py")
organ = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(organ)


def _ports():
    return json.loads(PORTS.read_text())


def _vocab():
    return json.loads(TYPES.read_text())["types"]


def test_ports_json_parses_and_has_shape():
    p = _ports()
    assert isinstance(p["inputs"], list) and isinstance(p["outputs"], list)
    assert p["outputs"], "must declare at least one output port"
    for grp in ("inputs", "outputs"):
        for port in p[grp]:
            assert isinstance(port["name"], str) and port["name"]
            assert isinstance(port["type"], str) and port["type"]


def test_every_port_type_exists_in_vocabulary():
    vocab = _vocab()
    p = _ports()
    for port in p["inputs"] + p["outputs"]:
        assert port["type"] in vocab, f"unknown type {port['type']}"


def test_proposed_types_are_flagged_and_have_schema():
    vocab = _vocab()
    for name in ("MachineSnapshot", "FleetMachineTruth"):
        assert name in vocab, f"{name} missing from vocabulary"
        assert vocab[name].get("proposed") is True, f"{name} must be flagged proposed"
        assert vocab[name].get("schema"), f"{name} must pin a schema"


def test_decide_reads_each_declared_input_name():
    declared = [p["name"] for p in _ports()["inputs"]]
    read_union = set()
    for s in sorted(SAMPLES.glob("*.json")):
        payload = json.loads(s.read_text())
        tracked = _Tracking(payload["state"])
        organ.decide(tracked, payload.get("context"))
        read_union |= tracked.read_keys
    for name in declared:
        assert name in read_union, f"input '{name}' never read; saw {sorted(read_union)}"


def test_decide_writes_each_declared_output_name():
    declared = [p["name"] for p in _ports()["outputs"]]
    for s in sorted(SAMPLES.glob("*.json")):
        payload = json.loads(s.read_text())
        out = organ.decide(payload["state"], payload.get("context"))["output"]
        for name in declared:
            assert name in out, f"{s.name}: output '{name}' not written"


def test_machine_truth_port_mirrors_flat_verdict_keys():
    # The wrapped port must carry the same values as the flat back-compat keys.
    payload = json.loads((SAMPLES / "contributing.json").read_text())
    out = organ.decide(payload["state"], payload.get("context"))["output"]
    mt = out["machine_truth"]
    for k in organ._VERDICT_KEYS:
        assert mt[k] == out[k], f"machine_truth.{k} diverges from flat output[{k}]"
    assert "machine_truth" not in mt, "wrapper must not nest itself"


def test_ports_check_script_passes():
    r = subprocess.run([sys.executable, str(HERE / "ports_check.py")],
                       capture_output=True, text=True)
    assert r.returncode == 0, f"ports_check.py failed:\n{r.stdout}\n{r.stderr}"


class _Tracking(dict):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.read_keys = set()

    def __getitem__(self, k):
        self.read_keys.add(k)
        return super().__getitem__(k)

    def get(self, k, d=None):
        self.read_keys.add(k)
        return super().get(k, d)

    def __contains__(self, k):
        self.read_keys.add(k)
        return super().__contains__(k)
