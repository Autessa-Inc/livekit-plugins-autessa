# Copyright 2026 Autessa, Inc.
# SPDX-License-Identifier: Apache-2.0
"""What one turn of a real AgentSession does with each firewall answer at each phase."""

from __future__ import annotations

import pytest
from livekit import rtc
from livekit.agents import Agent
from livekit.agents.voice import ModelSettings
from playing import HELLO, REPLY, Played, play

from autessa.firewall.testing import ScenarioServer
from livekit.plugins.autessa import AutessaFirewall, AutessaFirewallAgent

SAFE = "The policy's reply."
OWN = "My own reply."
QUESTION = "What is today's word?"
PENDING = "This is waiting for approval. Try the same call again once it's approved."
CHALLENGE = {"challenge": {"challengeId": "ch_1", "prompt": QUESTION}}
TOOLS = [{"name": "lookup_order", "description": "Find an order."}, {"name": "helper", "description": "Help."}]
SEND = {
    "USER_INPUT": {"phase": "USER_INPUT", "text": "Move $500 to my new account."},
    "TOOL_DEFINITIONS": {"phase": "TOOL_DEFINITIONS", "tools": TOOLS},
    "TOOL_CALL": {"phase": "TOOL_CALL", "toolName": "lookup_order", "args": {"order_id": "1042"}},
    "TOOL_RESULT": {"phase": "TOOL_RESULT", "toolName": "lookup_order", "result": "shipped"},
    "FINAL_RESPONSE": {"phase": "FINAL_RESPONSE", "text": "Your order ships tomorrow."},
}
BOTH = ["lookup_order", "helper"]

# phase: what happens when the step goes ahead, then what differs when it is stopped.
PASSES = {
    "USER_INPUT": dict(said=[REPLY], asked=["Move $500 to my new account."], kept=["Move $500 to my new account."], offered=[]),
    "TOOL_DEFINITIONS": dict(said=[REPLY], asked=[HELLO], kept=[HELLO], offered=BOTH),
    "TOOL_CALL": dict(said=[REPLY], asked=[HELLO], kept=[HELLO], offered=["lookup_order"], ran=["lookup_order"], outputs=["ok"]),
    "TOOL_RESULT": dict(said=[REPLY], asked=[HELLO], kept=[HELLO], offered=["lookup_order"], ran=["lookup_order"], outputs=["shipped"]),
    "FINAL_RESPONSE": dict(said=["Your order ships tomorrow."], asked=[HELLO], kept=[HELLO], offered=[]),
}
STOPPED = {
    "USER_INPUT": dict(said=[SAFE], asked=[], kept=["[message removed by policy]"], offered=None),
    "TOOL_DEFINITIONS": dict(offered=[]),
    "TOOL_CALL": dict(ran=[], outputs=["This can't be done."]),
    "TOOL_RESULT": dict(outputs=["Result removed by policy."]),
    "FINAL_RESPONSE": dict(said=[SAFE]),
}

# (phase, the server's answer, what differs from a step that goes ahead)
TABLE = [
    *[(p, {"action": a}, {}) for p in SEND for a in ("ALLOW", "FLAG")],
    *[(p, {"action": a}, STOPPED[p]) for p in SEND for a in ("BLOCK", "SOMETHING_NEW")],
    *[(p, {"action": a, "enforced": False, "redactedText": "[MASKED]", **CHALLENGE}, {})
      for p in SEND for a in ("ALLOW", "FLAG", "CHALLENGE", "REQUIRE_APPROVAL", "BLOCK", "SOMETHING_NEW")],
    # An instruction this version doesn't know stops the step, whatever the action.
    *[(p, {"action": "ALLOW", "instructions": [{"type": "something_new"}]}, STOPPED[p]) for p in SEND],
    # The instructions count, not the action.
    *[(p, {"action": "BLOCK", "instructions": [{"type": "pass"}]}, {}) for p in SEND],
    ("USER_INPUT", {"action": "CHALLENGE", **CHALLENGE}, {**STOPPED["USER_INPUT"], "said": [QUESTION]}),
    ("USER_INPUT", {"action": "CHALLENGE", "challenge": {"prompt": QUESTION}}, STOPPED["USER_INPUT"]),  # no id: can't be asked
    ("TOOL_DEFINITIONS", {"action": "CHALLENGE", **CHALLENGE}, STOPPED["TOOL_DEFINITIONS"]),
    ("TOOL_CALL", {"action": "CHALLENGE", **CHALLENGE}, {"said": [QUESTION, REPLY]}),  # answered: checked again, then ALLOW
    ("TOOL_CALL", {"action": "CHALLENGE", "challenge": {"prompt": QUESTION}}, STOPPED["TOOL_CALL"]),
    ("TOOL_RESULT", {"action": "CHALLENGE", **CHALLENGE}, STOPPED["TOOL_RESULT"]),
    ("FINAL_RESPONSE", {"action": "CHALLENGE", **CHALLENGE}, STOPPED["FINAL_RESPONSE"]),
    *[(p, {"action": "REQUIRE_APPROVAL"}, {**STOPPED[p], **({"outputs": [PENDING]} if p == "TOOL_CALL" else {})}) for p in SEND],
    ("USER_INPUT", {"action": "ALLOW", "redactedText": "[MASKED]"}, {"asked": ["[MASKED]"], "kept": ["[MASKED]"]}),
    ("TOOL_RESULT", {"action": "ALLOW", "redactedText": "[MASKED]"}, {"outputs": ["[MASKED]"]}),
    ("FINAL_RESPONSE", {"action": "ALLOW", "redactedText": "[MASKED]"}, {"said": ["[MASKED]"]}),
    ("TOOL_DEFINITIONS", {"action": "BLOCK", "withheldTools": ["helper"]}, {"offered": ["lookup_order"]}),
    # The server sends no reply of its own: the app's is used.
    ("USER_INPUT", {"action": "BLOCK", "safeReply": None}, {**STOPPED["USER_INPUT"], "said": [OWN]}),
    ("FINAL_RESPONSE", {"action": "BLOCK", "safeReply": None}, {"said": [OWN]}),
]


def _id(row) -> str:
    phase, answer, _ = row
    extra = [k for k in answer if k not in ("action", "enforced", "challenge")]
    return "-".join([phase, answer["action"], *(["monitor"] if answer.get("enforced") is False else []), *extra])


@pytest.mark.parametrize("row", TABLE, ids=[_id(r) for r in TABLE])
async def test_answer_at_phase(row):
    phase, answer, differs = row
    server = ScenarioServer([(200, {"enforced": True, "safeReply": SAFE, **answer})], match=lambda path, body: body["phase"] == phase)
    got = await play(server, SEND[phase], blocked_message=OWN, subject_id="user-7")
    assert got == Played(**{**PASSES[phase], **differs})


async def test_the_agent_sends_no_voice_checks(monkeypatch):
    heard: list[int] = []

    async def fake_stt_node(agent, audio, model_settings):
        async for frame in audio:
            heard.append(len(bytes(frame.data)))
        return
        yield  # an async generator that transcribes nothing

    async def audio():
        yield rtc.AudioFrame(data=b"\x01\x00" * 4, sample_rate=16000, num_channels=1, samples_per_channel=4)

    monkeypatch.setattr(Agent.default, "stt_node", fake_stt_node)
    assert AutessaFirewallAgent.stt_node is Agent.stt_node
    agent = AutessaFirewallAgent(instructions="x", firewall=AutessaFirewall(api_key="k:s"))
    assert [e async for e in agent.stt_node(audio(), ModelSettings())] == [] and heard == [8]
    await agent.autessa_firewall.aclose()
