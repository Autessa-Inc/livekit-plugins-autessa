# Copyright 2026 Autessa, Inc.
# SPDX-License-Identifier: Apache-2.0
"""The README's "What the firewall checks" table matches what the plugin inspects."""

from __future__ import annotations

import re
from pathlib import Path

from test_decision_table import SEND

ROOT = Path(__file__).resolve().parents[1]
PHASES = ("USER_INPUT", "TOOL_DEFINITIONS", "TOOL_CALL", "TOOL_RESULT", "FINAL_RESPONSE", "VOICE")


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
    assert _readme_points() == {phase: phase in SEND for phase in PHASES}
