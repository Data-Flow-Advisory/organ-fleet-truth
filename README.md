# Fleet Truth Organ

A **pure decider** that classifies a single fleet worker machine's **truth** —
`contributing` / `idle` / `stalled` / `ghost` — from *measured output* and
activity timestamps, never from heartbeat liveness alone. Extracted from
discovery-engine's `app/services/fleet_truth.py`.

> **Output is truth; heartbeat is just a hint.** A machine that heartbeats
> happily but produces nothing is *idle*, not healthy. A machine that produced
> work recently is *contributing* even if its heartbeat went quiet. And a
> silent, never-fed machine is a *ghost* that can be archived — unless it's
> protected.

## What it does

Given the already-fetched measurement atoms for one machine, the organ makes
**two** pure decisions the source draws and surfaces both:

1. **`status`** — the observability label (`classify_machine`):
   - `contributing` — produced output within the recency window (default 2h).
   - `idle` — heartbeat fresh (< 10m) but no recent output (feed it work).
   - `stalled` — heartbeat went quiet 10–60m ago with no recent output.
   - `ghost` — heartbeat older than the ghost window (default 3d) with no output.
   - `unknown` — nothing to judge (conservative fail-safe).

2. **`archive_candidate`** — the actionable archival gate (`find_ghost_machines`):
   stale-or-absent heartbeat **AND** no output within the ghost-output window
   **AND** not on the protect-list (accounts/MACs that must never be archived).

The two are kept distinct on purpose because the **source diverges**: a
never-heartbeated machine (`last_seen_at` absent) reads `status="idle"` (the
`classify_machine` else-branch) yet `archive_candidate=true` (the
`find_ghost_machines` gate treats `last_seen_at IS NULL` as a ghost candidate).
That divergence is reproduced faithfully, not papered over.

The impure parts stay in the **spine**: fetching the atoms from the DB (the
freshest completed `LocalCronWorkItem`, the freshest `anthropic_local` `ApiCall`,
the 7-day output count, the 4h burn), running `unscoped()`, reading the wall
clock, and actually archiving the ghost rows. The organ is *handed* the atoms in
`state.machine` and only *advises*.

## Input contract

```json
{
  "state": {
    "now": "2026-06-11T12:00:00Z",
    "machine": {
      "machine_id": 7,
      "mac_address": "92:00:08:05:b6:82",
      "machine_type": "cloud_routine",
      "account_id": 18,
      "last_output_at": "2026-06-11T11:35:00Z",
      "last_seen_at": "2026-06-11T11:59:30Z",
      "output_count_7d": 184,
      "burn_tokens_4h": 42000000,
      "active_items": [18405]
    }
  },
  "context": {
    "output_window_hours": 2,
    "heartbeat_fresh_minutes": 10,
    "stalled_min_minutes": 10,
    "stalled_max_minutes": 60,
    "ghost_window_days": 3,
    "ghost_output_window_days": 3,
    "protect_account_ids": [2, 18],
    "protect_macs": ["92:00:07:f8:f2:47", "92:00:08:05:b6:82"]
  }
}
```

### Fields

- **state.machine** (dict, required): the measurement atoms for one machine.
  - **last_output_at** (str|null): freshest of `{last completed item, last
    `anthropic_local` ApiCall}` — the spine unifies the two sources into one
    "most recent output" timestamp.
  - **last_seen_at** (str|null): last heartbeat. `null` = never heartbeated.
  - **machine_type** (str|null): `"cloud_routine"` for cloud routines; `null`/
    other for physical boxes.
  - **account_id** (int|null) / **mac_address** (str): matched against the
    protect-list.
  - **output_count_7d**, **burn_tokens_4h**, **active_items**: informational
    pass-throughs (not part of the decision; carried for the spine's display).
- **state.now** (str|null): reference clock. *Optional* — when absent the organ
  anchors deterministically to the machine's freshest timestamp (never reads the
  wall clock). Both `...Z` and naive ISO-8601 are accepted (normalised to UTC).
- **context** (optional — the organ works with it absent): thresholds and
  protect-lists; all default to the source's `fleet_truth.py` constants.

## Output contract

```json
{
  "output": {
    "status": "contributing",
    "is_contributing": true,
    "has_recent_output": true,
    "heartbeat_age_s": 30.0,
    "output_age_s": 1500.0,
    "archive_candidate": false,
    "protected": true,
    "recommendation": "none",
    "machine_id": 7,
    "mac_address": "92:00:08:05:b6:82",
    "checked_at": "2026-06-11T12:00:00"
  },
  "rationale": "92:00:08:05:b6:82 is CONTRIBUTING: produced output 0.4h ago ...",
  "self_metric": {
    "confidence": 1.0,
    "decision_path": "contributing",
    "status": "contributing",
    "archive_candidate": false
  }
}
```

`recommendation` is one of `none` (contributing), `feed` (idle),
`investigate` (stalled / non-archivable ghost), `archive_candidate`,
`hold_protected` (ghost-eligible but protected), or `unknown`. On malformed or
empty `state` the organ returns `status="unknown"`, `archive_candidate=false`
and low confidence — **never** a confident-wrong "archive this machine".

## Run it

```bash
# from stdin
echo '{"state": {"now":"2026-06-11T12:00:00Z","machine":{"mac_address":"x","last_output_at":"2026-06-11T11:35:00Z","last_seen_at":"2026-06-11T11:59:00Z"}}}' | python3 organ.py

# from a sample file
ORGAN_INPUT=samples/ghost_archive_candidate.json python3 organ.py
```

## Test

```bash
python -m pytest -q
```

## Purity guarantees

- No DB / network / filesystem / clock access in `decide()`.
- Deterministic given the same input.
- Fails safe to a conservative **unknown / no-archive** verdict on malformed or
  empty `state` (never a confident-wrong archive).
- Stdlib-only.

See [`CONTRACT.md`](CONTRACT.md) for the full organ interface. Conformance
(shadow-run on the committed samples + the test suite) runs in CI via
`.github/workflows/conformance.yml`.
