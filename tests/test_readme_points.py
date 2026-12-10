# Copyright 2026 Autessa, Inc.
# SPDX-License-Identifier: Apache-2.0
"""The README's "What the firewall checks" table matches what the plugin inspects.

What the plugin inspects comes from the decision x phase table, which runs the real code:
a phase whose row is NOT_INSPECTED is never sent to the firewall.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PHASES = ("USER_INPUT", "TOOL_DEFINITIONS", "TOOL_CALL", "TOOL_RESULT", "FINAL_RESPONSE", "VOICE")


def _t0_table():
    spec = importlib.util.spec_from_file_location("t0_baseline", ROOT / "tests" / "test_t0_decision_phase_baseline.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.TABLE


def _readme_points() -> dict[str, bool]:
    """Phase -> checked, from the README table rows ``| PHASE ... | Yes / **No** | ... |``."""
    points: dict[str, bool] = {}
    for line in (ROOT / "README.md").read_text(encoding="utf-8").splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 3:
            continue
        phase = re.match(r"[A-Z_]+", cells[0])
        if phase and phase.group(0) in PHASES:
            checked = not cells[1].startswith("**No**")
            points[phase.group(0)] = points.get(phase.group(0), False) or checked
    return points


def test_readme_names_every_point_and_claims_none_it_does_not_check():
    not_inspected = {row[0].split("/")[0] for row in _t0_table() if row[4] == "NOT_INSPECTED"}
    points = _readme_points()
    assert set(points) == set(PHASES), "the README table must name every point"
    for phase in PHASES:
        assert points[phase] == (phase not in not_inspected), phase


def test_readme_row_for_ask_to_verify_at_a_tool_call_matches_the_plugin():
    # The "What needs more than one line" row goes stale once tool-call challenges work (PR #7):
    # whichever of #6 and #7 merges second must update it, and this test fails until it does.
    outcome = next(row[4] for row in _t0_table() if row[:3] == ("TOOL_CALL", "CHALLENGE", True))
    row = next(
        line for line in (ROOT / "README.md").read_text(encoding="utf-8").splitlines() if line.startswith("| Ask to verify at a tool call |")
    )
    assert ("Not completed yet" in row) == (outcome == "RAISES:ToolError"), (outcome, row)
