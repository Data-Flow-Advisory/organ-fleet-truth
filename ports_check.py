#!/usr/bin/env python3
"""Conformance check for the connection standard (CONNECTORS.md).

Asserts, for this organ:

  1. ``ports.json`` parses and has the ``{inputs:[{name,type,required}],
     outputs:[{name,type}]}`` shape.
  2. Every ``type`` named by a port exists in the shared vocabulary
     (the vendored ``types.json`` snapshot, plus any types this PR proposes).
  3. ``decide`` actually **reads** each declared input name under ``state`` and
     **writes** each declared output name under ``output`` — sampled against the
     organ's own committed ``samples/``.

The read-witness is a real proof, not a text match: ``state`` is wrapped in a
``_TrackingState`` proxy that records every ``[]`` / ``.get()`` / ``in`` access,
so a declared input that ``decide`` never touches fails the check. The
write-check runs the organ on each sample and asserts the declared output key is
present in the returned ``output``.

Exit 0 = conformant; non-zero = a violation (printed to stderr). Stdlib-only so
the conformance Action can run it without installing anything.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

HERE = Path(__file__).parent
ORGAN = HERE / "organ.py"
PORTS = HERE / "ports.json"
TYPES = HERE / "types.json"
SAMPLES = HERE / "samples"


def _load_organ():
    spec = importlib.util.spec_from_file_location("fleet_truth_organ", ORGAN)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _TrackingState(dict):
    """A dict that records the keys read from it (via [], .get, or `in`).

    ``dict.get`` is a C-level method that does NOT dispatch back to
    ``__getitem__``, so it must be overridden explicitly or reads through
    ``state.get("machine")`` would go unwitnessed."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.read_keys: set = set()

    def __getitem__(self, key):
        self.read_keys.add(key)
        return super().__getitem__(key)

    def get(self, key, default=None):
        self.read_keys.add(key)
        return super().get(key, default)

    def __contains__(self, key):
        self.read_keys.add(key)
        return super().__contains__(key)


def _fail(msg: str) -> None:
    print(f"PORTS CHECK FAIL: {msg}", file=sys.stderr)
    raise SystemExit(1)


def main() -> int:
    # 1. ports.json parses + shape -------------------------------------------
    if not PORTS.exists():
        _fail("ports.json is missing")
    try:
        ports = json.loads(PORTS.read_text())
    except json.JSONDecodeError as e:
        _fail(f"ports.json does not parse: {e}")

    if not isinstance(ports, dict):
        _fail("ports.json must be an object")
    inputs = ports.get("inputs", [])
    outputs = ports.get("outputs", [])
    if not isinstance(inputs, list) or not isinstance(outputs, list):
        _fail("ports.json 'inputs' and 'outputs' must be lists")
    if not outputs:
        _fail("ports.json declares no outputs")

    for grp, items in (("inputs", inputs), ("outputs", outputs)):
        for p in items:
            if not isinstance(p, dict) or "name" not in p or "type" not in p:
                _fail(f"{grp} entry missing name/type: {p!r}")
            if not isinstance(p["name"], str) or not isinstance(p["type"], str):
                _fail(f"{grp} entry name/type must be strings: {p!r}")

    # 2. every type exists in the vocabulary ---------------------------------
    if not TYPES.exists():
        _fail("types.json (vendored vocabulary) is missing")
    vocab = json.loads(TYPES.read_text()).get("types", {})
    if not isinstance(vocab, dict) or not vocab:
        _fail("types.json has no 'types' map")
    for p in inputs + outputs:
        if p["type"] not in vocab:
            _fail(f"port '{p['name']}' references unknown type '{p['type']}' "
                  f"(not in types.json vocabulary)")

    # 3a. decide READS each declared input name ------------------------------
    organ = _load_organ()
    samples = sorted(SAMPLES.glob("*.json"))
    if not samples:
        _fail("no samples/ to validate read/write against")

    declared_inputs = [p["name"] for p in inputs]
    declared_outputs = [p["name"] for p in outputs]
    read_union: set = set()
    for s in samples:
        payload = json.loads(s.read_text())
        tracked = _TrackingState(payload["state"])
        organ.decide(tracked, payload.get("context"))
        read_union |= tracked.read_keys
    for name in declared_inputs:
        if name not in read_union:
            _fail(f"declared input '{name}' is never read from state by decide() "
                  f"across the samples (read: {sorted(read_union)})")

    # 3b. decide WRITES each declared output name ----------------------------
    for s in samples:
        payload = json.loads(s.read_text())
        result = organ.decide(payload["state"], payload.get("context"))
        out = result.get("output")
        if not isinstance(out, dict):
            _fail(f"{s.name}: decide() returned no 'output' object")
        for name in declared_outputs:
            if name not in out:
                _fail(f"{s.name}: declared output '{name}' not written under "
                      f"output (got keys: {sorted(out)})")

    proposed = [k for k, v in vocab.items()
                if isinstance(v, dict) and v.get("proposed")]
    print(f"PORTS CHECK OK: {len(inputs)} input(s), {len(outputs)} output(s); "
          f"types resolve in vocabulary ({len(vocab)} types, "
          f"proposed-by-this-PR: {proposed or 'none'}); "
          f"reads {declared_inputs} and writes {declared_outputs} "
          f"verified across {len(samples)} sample(s).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
