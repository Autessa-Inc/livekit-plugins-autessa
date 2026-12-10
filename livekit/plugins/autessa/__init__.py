# Copyright 2026 Autessa, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Autessa plugin for LiveKit Agents: the AI Application Firewall, SecurePass redaction, call grading and Agent Cards."""

from livekit.agents import Plugin

from .cards import CARD_TOOL_NAMES, AutessaCardTools
from .evals import AutessaCallGrader, grade_transcript, transcript_turns
from .firewall import AutessaFirewall, AutessaFirewallAgent, tool_definitions_from
from .log import logger
from .redact import AGENT_CHANNEL, USER_CHANNEL, AutessaRecorder, RedactionResult
from .version import __version__

__all__ = [
    "AutessaFirewall",
    "AutessaFirewallAgent",
    "AutessaRecorder",
    "RedactionResult",
    "AutessaCallGrader",
    "grade_transcript",
    "transcript_turns",
    "tool_definitions_from",
    "AutessaCardTools",
    "CARD_TOOL_NAMES",
    "USER_CHANNEL",
    "AGENT_CHANNEL",
    "__version__",
]


class AutessaPlugin(Plugin):
    def __init__(self) -> None:
        super().__init__(__name__, __version__, __package__, logger)


Plugin.register_plugin(AutessaPlugin())
