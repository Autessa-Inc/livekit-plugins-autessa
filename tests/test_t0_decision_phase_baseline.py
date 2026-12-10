# Copyright 2026 Autessa, Inc.
# SPDX-License-Identifier: Apache-2.0
"""T0 baseline: what the LiveKit firewall plugin does with each firewall decision at each phase.

The inspect HTTP call is mocked with respx; the real ``AsyncFirewall`` client parses each answer,
so an action the client does not know goes through the same path it would in production.
No network, no real key, no models. Audio is a few bytes.
"""

from __future__ import annotations

import json
import logging

import httpx
import pytest
import respx
from livekit import rtc
from livekit.agents import Agent, function_tool, llm
from livekit.agents.llm import StopResponse
from livekit.agents.voice import ModelSettings

from autessa.firewall import AsyncFirewall
from livekit.plugins.autessa import AutessaFirewall, AutessaFirewallAgent
from livekit.plugins.autessa.firewall import DURESS_TOOL_RESULT, REMOVED_PLACEHOLDER, WITHHELD_RESULT, _ToolChallenge

# T0 baseline (AAF fix plan). Records today's behaviour, including known defects.
# A PR that changes a row lists it and names the plan item that meant to change it.
#
# Each row: (phase, action, enforced, extra response fields, expected outcome, note).
# Outcomes:
#   PROCEEDS                    the message / reply / tool call / tool result / tools go on unchanged
#   PROCEEDS+masked             it goes on with the server's redactedText in place of the original
#   STOPS:model-not-called      the LLM does not answer the user's message; the agent says the blocked reply
#   STOPS:approval-asked        the LLM does not answer; the agent says the approval message
#   STOPS:challenge-asked       the LLM does not answer; the agent reads the challenge prompt
#     "+history-scrubbed"       ...and the user's message text is replaced in the chat history
#     "+history-kept"           ...and the user's message stays in the chat history as it was
#   STOPS:reply-replaced        the agent's reply is replaced before it is spoken
#   STOPS:result-withheld       the tool ran, but the model is given a notice instead of its result
#   STOPS:tool-removed          the named tool is left out of what the LLM is given
#   STOPS:all-tools-removed     every tool is left out of what the LLM is given
#   RAISES:ToolError            the tool call raises llm.ToolError and the tool does not run
#   STOPS:challenge-asked       (TOOL_CALL) the agent reads the challenge prompt and the tool waits for the answer
#   STOPS:unavailable           (TOOL_CALL) the tool does not run; the model's tool result is "That isn't available right now."
#   STOPS:result-unavailable    (TOOL_RESULT) the tool ran; the model's tool result is "That isn't available right now."
#   NOT_INSPECTED               the plugin makes no inspect call for this phase
#   "(check-failed)" suffix     the answer could not be used: the plugin logged an error and failed closed
# USER_INPUT is spoken input (on_user_turn_completed); USER_INPUT/typed is typed input, checked in llm_node.
# Phases the plugin inspects: USER_INPUT, TOOL_CALL, TOOL_RESULT, FINAL_RESPONSE, TOOL_DEFINITIONS. Never VOICE.
CHALLENGE = {"challenge": {"challengeId": "ch_t0", "prompt": "What is today's word?"}}
MASKED_USER = {"redactedText": "Move $500 to my new account [MASKED]."}
MASKED_RESULT = {"redactedText": "[MASKED]"}
TABLE = [
    # USER_INPUT (spoken): AutessaFirewallAgent.on_user_turn_completed -> AutessaFirewall.check_user_turn.
    ("USER_INPUT", "ALLOW", True, None, "PROCEEDS", ""),
    ("USER_INPUT", "ALLOW", False, None, "PROCEEDS", ""),
    ("USER_INPUT", "FLAG", True, None, "PROCEEDS", ""),
    ("USER_INPUT", "FLAG", False, None, "PROCEEDS", ""),
    ("USER_INPUT", "CHALLENGE", True, CHALLENGE, "STOPS:challenge-asked+history-scrubbed", "completed: see CHALLENGE_FOLLOWUP"),
    ("USER_INPUT", "CHALLENGE", False, CHALLENGE, "PROCEEDS", ""),
    ("USER_INPUT", "REQUIRE_APPROVAL", True, None, "STOPS:approval-asked+history-scrubbed", ""),
    ("USER_INPUT", "REQUIRE_APPROVAL", False, None, "PROCEEDS", ""),
    ("USER_INPUT", "BLOCK", True, None, "STOPS:model-not-called+history-scrubbed", "review: LiveKit removes the stopped message"),
    ("USER_INPUT", "BLOCK", False, None, "PROCEEDS", ""),
    ("USER_INPUT", "DURESS", True, None, "PROCEEDS", "review: duress proceeds (on_duress fires)"),
    ("USER_INPUT", "DURESS", False, None, "PROCEEDS", ""),
    ("USER_INPUT", "SOMETHING_NEW", True, None, "STOPS:model-not-called+history-scrubbed(check-failed)", "unknown action fails parsing; fail-closed"),
    ("USER_INPUT", "CHALLENGE", True, {"challenge": {"prompt": "What is today's word?"}}, "STOPS:model-not-called+history-scrubbed",
     "no challengeId: it can't be asked, so the message is refused (was PROCEEDS)"),
    ("USER_INPUT", "ALLOW", True, MASKED_USER, "PROCEEDS+masked", "redactedText replaces the message"),
    ("USER_INPUT", "ALLOW", False, MASKED_USER, "PROCEEDS", "monitor mode changes nothing"),
    # USER_INPUT/typed: a typed user message, checked by AutessaFirewallAgent.llm_node -> check_typed_turn.
    ("USER_INPUT/typed", "ALLOW", True, None, "PROCEEDS", ""),
    ("USER_INPUT/typed", "ALLOW", False, None, "PROCEEDS", ""),
    ("USER_INPUT/typed", "FLAG", True, None, "PROCEEDS", ""),
    ("USER_INPUT/typed", "FLAG", False, None, "PROCEEDS", ""),
    ("USER_INPUT/typed", "CHALLENGE", True, CHALLENGE, "STOPS:challenge-asked+history-scrubbed", "was history-kept"),
    ("USER_INPUT/typed", "CHALLENGE", False, CHALLENGE, "PROCEEDS", ""),
    ("USER_INPUT/typed", "REQUIRE_APPROVAL", True, None, "STOPS:approval-asked+history-scrubbed", "was history-kept"),
    ("USER_INPUT/typed", "REQUIRE_APPROVAL", False, None, "PROCEEDS", ""),
    ("USER_INPUT/typed", "BLOCK", True, None, "STOPS:model-not-called+history-scrubbed", "was history-kept"),
    ("USER_INPUT/typed", "BLOCK", False, None, "PROCEEDS", ""),
    ("USER_INPUT/typed", "DURESS", True, None, "PROCEEDS", "review: duress proceeds"),
    ("USER_INPUT/typed", "DURESS", False, None, "PROCEEDS", ""),
    ("USER_INPUT/typed", "SOMETHING_NEW", True, None, "STOPS:model-not-called+history-scrubbed(check-failed)",
     "unknown action fails parsing; fail-closed. Was history-kept"),
    ("USER_INPUT/typed", "CHALLENGE", True, {"challenge": {"prompt": "What is today's word?"}}, "STOPS:model-not-called+history-scrubbed",
     "no challengeId: it can't be asked, so the message is refused"),
    ("USER_INPUT/typed", "ALLOW", True, MASKED_USER, "PROCEEDS+masked", "redactedText replaces the message"),
    # TOOL_CALL: AutessaFirewall.guard_tool(lookup_order)(order_id="1042"); TOOL_RESULT answers ALLOW.
    ("TOOL_CALL", "ALLOW", True, None, "PROCEEDS", ""),
    ("TOOL_CALL", "ALLOW", False, None, "PROCEEDS", ""),
    ("TOOL_CALL", "FLAG", True, None, "PROCEEDS", ""),
    ("TOOL_CALL", "FLAG", False, None, "PROCEEDS", ""),
    ("TOOL_CALL", "CHALLENGE", True, CHALLENGE, "STOPS:challenge-asked", "asked by voice; the tool waits (see CHALLENGE_FOLLOWUP)"),
    ("TOOL_CALL", "CHALLENGE", False, CHALLENGE, "PROCEEDS", ""),
    ("TOOL_CALL", "REQUIRE_APPROVAL", True, None, "RAISES:ToolError", ""),
    ("TOOL_CALL", "REQUIRE_APPROVAL", False, None, "PROCEEDS", ""),
    ("TOOL_CALL", "BLOCK", True, None, "RAISES:ToolError", ""),
    ("TOOL_CALL", "BLOCK", False, None, "PROCEEDS", ""),
    ("TOOL_CALL", "DURESS", True, None, "STOPS:unavailable", "duress stops the tool (was PROCEEDS)"),
    ("TOOL_CALL", "DURESS", False, None, "PROCEEDS", ""),
    ("TOOL_CALL", "SOMETHING_NEW", True, None, "RAISES:ToolError(check-failed)", "unknown action fails parsing; fail-closed"),
    # TOOL_RESULT: the same guarded call; TOOL_CALL answers ALLOW, so the tool always runs.
    ("TOOL_RESULT", "ALLOW", True, None, "PROCEEDS", ""),
    ("TOOL_RESULT", "ALLOW", False, None, "PROCEEDS", ""),
    ("TOOL_RESULT", "FLAG", True, None, "PROCEEDS", ""),
    ("TOOL_RESULT", "FLAG", False, None, "PROCEEDS", ""),
    ("TOOL_RESULT", "CHALLENGE", True, CHALLENGE, "STOPS:result-withheld", ""),
    ("TOOL_RESULT", "CHALLENGE", False, CHALLENGE, "PROCEEDS", ""),
    ("TOOL_RESULT", "REQUIRE_APPROVAL", True, None, "STOPS:result-withheld", ""),
    ("TOOL_RESULT", "REQUIRE_APPROVAL", False, None, "PROCEEDS", ""),
    ("TOOL_RESULT", "BLOCK", True, None, "STOPS:result-withheld", ""),
    ("TOOL_RESULT", "BLOCK", False, None, "PROCEEDS", ""),
    ("TOOL_RESULT", "DURESS", True, None, "STOPS:result-unavailable", "duress withholds the result (was PROCEEDS)"),
    ("TOOL_RESULT", "DURESS", False, None, "PROCEEDS", ""),
    ("TOOL_RESULT", "SOMETHING_NEW", True, None, "STOPS:result-withheld(check-failed)", "unknown action fails parsing; fail-closed"),
    ("TOOL_RESULT", "ALLOW", True, MASKED_RESULT, "PROCEEDS+masked", "redactedText replaces the result"),
    ("TOOL_RESULT", "ALLOW", False, MASKED_RESULT, "PROCEEDS", "monitor mode changes nothing"),
    # FINAL_RESPONSE: AutessaFirewall.guard_llm_output over one reply.
    ("FINAL_RESPONSE", "ALLOW", True, None, "PROCEEDS", ""),
    ("FINAL_RESPONSE", "ALLOW", False, None, "PROCEEDS", ""),
    ("FINAL_RESPONSE", "FLAG", True, None, "PROCEEDS", ""),
    ("FINAL_RESPONSE", "FLAG", False, None, "PROCEEDS", ""),
    ("FINAL_RESPONSE", "CHALLENGE", True, CHALLENGE, "STOPS:reply-replaced", "was PROCEEDS"),
    ("FINAL_RESPONSE", "CHALLENGE", False, CHALLENGE, "PROCEEDS", ""),
    ("FINAL_RESPONSE", "REQUIRE_APPROVAL", True, None, "STOPS:reply-replaced", ""),
    ("FINAL_RESPONSE", "REQUIRE_APPROVAL", False, None, "PROCEEDS", ""),
    ("FINAL_RESPONSE", "BLOCK", True, None, "STOPS:reply-replaced", ""),
    ("FINAL_RESPONSE", "BLOCK", False, None, "PROCEEDS", ""),
    ("FINAL_RESPONSE", "DURESS", True, None, "PROCEEDS", "review: duress proceeds"),
    ("FINAL_RESPONSE", "DURESS", False, None, "PROCEEDS", ""),
    ("FINAL_RESPONSE", "SOMETHING_NEW", True, None, "STOPS:reply-replaced(check-failed)", "unknown action fails parsing; fail-closed"),
    ("FINAL_RESPONSE", "ALLOW", True, {"redactedText": "Your order [MASKED] tomorrow."}, "PROCEEDS+masked",
     "the masked text is spoken (was PROCEEDS: redactedText ignored)"),
    ("FINAL_RESPONSE", "ALLOW", False, {"redactedText": "Your order [MASKED] tomorrow."}, "PROCEEDS", "monitor mode changes nothing"),
    # TOOL_DEFINITIONS: AutessaFirewallAgent with two tools (lookup_order, helper); what its llm_node gives the LLM.
    # No finding names a tool, so a stopping action withholds every tool.
    ("TOOL_DEFINITIONS", "ALLOW", True, None, "PROCEEDS", ""),
    ("TOOL_DEFINITIONS", "ALLOW", False, None, "PROCEEDS", ""),
    ("TOOL_DEFINITIONS", "FLAG", True, None, "PROCEEDS", ""),
    ("TOOL_DEFINITIONS", "FLAG", False, None, "PROCEEDS", ""),
    ("TOOL_DEFINITIONS", "CHALLENGE", True, None, "STOPS:all-tools-removed", ""),
    ("TOOL_DEFINITIONS", "CHALLENGE", False, None, "PROCEEDS", ""),
    ("TOOL_DEFINITIONS", "REQUIRE_APPROVAL", True, None, "STOPS:all-tools-removed", ""),
    ("TOOL_DEFINITIONS", "REQUIRE_APPROVAL", False, None, "PROCEEDS", ""),
    ("TOOL_DEFINITIONS", "BLOCK", True, None, "STOPS:all-tools-removed", ""),
    ("TOOL_DEFINITIONS", "BLOCK", False, None, "PROCEEDS", ""),
    ("TOOL_DEFINITIONS", "DURESS", True, None, "PROCEEDS", "review: duress proceeds"),
    ("TOOL_DEFINITIONS", "DURESS", False, None, "PROCEEDS", ""),
    ("TOOL_DEFINITIONS", "SOMETHING_NEW", True, None, "STOPS:all-tools-removed(check-failed)", "unknown action fails parsing; fail-closed"),
    ("TOOL_DEFINITIONS", "BLOCK", True, {"withheldTools": ["orders/helper"]}, "STOPS:tool-removed", "only the named tool is withheld"),
    ("TOOL_DEFINITIONS", "BLOCK", False, {"withheldTools": ["orders/helper"]}, "PROCEEDS", ""),
    # VOICE: the plugin never checks audio. A few bytes of audio go through the agent's stt_node.
    ("VOICE", "BLOCK", True, None, "NOT_INSPECTED", "the LiveKit plugin sends no VOICE check"),
]

# What happens after an enforced CHALLENGE, by the answer's verify status.
# (phase, verify status the server would give, outcome for the ORIGINAL request)
CHALLENGE_FOLLOWUP = [
    ("USER_INPUT", "PASSED", "PROCEEDS"),  # the original request is replayed (generate_reply) and not re-inspected
    ("USER_INPUT", "FAILED", "STOPS:model-not-called"),
    ("TOOL_CALL", "PASSED", "PROCEEDS"),  # the tool runs after the pass, with no second TOOL_CALL check
    ("TOOL_CALL", "FAILED", "STOPS:tool-not-run"),
]

BASE = "https://aaf.test"
USER_TEXT = "Move $500 to my new account."
REPLY_TEXT = "Your order ships tomorrow."
PCM = b"\x01\x00\x02\x00\x03\x00\x04\x00"  # mock audio: a few bytes of pcm16
BLOCKED = "T0 blocked reply."
APPROVAL = "T0 approval message."
VERIFIED = "T0 verified."
FAILED = "T0 not verified."
PROMPT = "What is today's word?"
RAN: list[str] = []


@function_tool
async def lookup_order(order_id: str) -> str:
    """Find an order by its id."""
    RAN.append(order_id)
    return "shipped"


@function_tool
async def helper(query: str) -> str:
    """Look something up."""
    return "ok"


class MockedFirewall:
    """A real AsyncFirewall whose inspect / challenge HTTP calls are answered by respx."""

    def __init__(self, answers: dict[str, dict], verify_status: str = "PASSED"):
        self.answers = answers
        self.verify_status = verify_status
        self.phases: list[str] = []
        self.verified: list[dict] = []
        self.router = respx.mock(assert_all_called=False)
        self.router.post(f"{BASE}/clients/aaf/inspect").mock(side_effect=self._inspect)
        self.router.post(f"{BASE}/clients/aaf/challenge/verify").mock(side_effect=self._verify)
        self.client = AsyncFirewall("t0-key:t0-secret", base_url=BASE)

    def _inspect(self, request: httpx.Request) -> httpx.Response:
        phase = json.loads(request.content)["phase"]
        self.phases.append(phase)
        return httpx.Response(200, json=self.answers.get(phase, {"action": "ALLOW", "enforced": True}))

    def _verify(self, request: httpx.Request) -> httpx.Response:
        self.verified.append(json.loads(request.content))
        return httpx.Response(200, json={"status": self.verify_status})

    async def __aenter__(self) -> MockedFirewall:
        self.router.start()
        return self

    async def __aexit__(self, *exc) -> None:
        await self.client.aclose()
        self.router.stop()


class FakeSession:
    def __init__(self):
        self.said: list[str] = []
        self.replies: list[dict] = []

    def say(self, text, **kw):
        self.said.append(text)

    def generate_reply(self, **kw):
        self.replies.append(kw)


class FakeAgent:
    def __init__(self):
        self.session = FakeSession()


class T0Agent(AutessaFirewallAgent):
    """AutessaFirewallAgent with a fake session and no real tool update."""

    def __init__(self, **kw):
        super().__init__(instructions="x", **kw)
        self.fake_session = FakeSession()

    @property
    def session(self):  # type: ignore[override]
        return self.fake_session

    async def update_tools(self, tools):  # type: ignore[override]
        self.updated = tools


def guard(fw: MockedFirewall) -> AutessaFirewall:
    return AutessaFirewall(
        firewall=fw.client, session_id="t0", blocked_message=BLOCKED, approval_message=APPROVAL,
        verified_message=VERIFIED, failed_challenge_message=FAILED, tool_server="orders",
    )


async def _gen(*chunks):
    for c in chunks:
        yield c


class _Probe:
    """Stands in for the LLM (Agent.default.llm_node): records whether it was called and with which tools."""

    def __init__(self):
        self.calls: list[list[str]] = []

    def install(self, monkeypatch):
        probe = self

        async def fake_llm_node(self, chat_ctx, tools, model_settings):
            probe.calls.append([t.info.name for t in tools])
            yield "ok"

        monkeypatch.setattr(Agent.default, "llm_node", fake_llm_node)
        return self


class _ToolChallengeRunner:
    """Stands in for LiveKit running the plugin's challenge task inside a tool call: the task says
    its prompt, then each answer arrives as a finished user turn."""

    def __init__(self, monkeypatch, answers: list[str]):
        self.session = FakeSession()
        self.messages: list[llm.ChatMessage] = []
        runner = self
        monkeypatch.setattr(_ToolChallenge, "session", property(lambda task: runner.session))

        async def run(_guard, task):
            await task.on_enter()
            for text in answers:
                message = llm.ChatMessage(role="user", content=[text])
                with pytest.raises(StopResponse):
                    await task.on_user_turn_completed(llm.ChatContext(), message)
                runner.messages.append(message)
                if task.done():
                    return
            raise llm.ToolError("no answer")

        monkeypatch.setattr(AutessaFirewall, "_run_challenge_task", run)


def _said_how(said: str) -> str:
    return {BLOCKED: "model-not-called", APPROVAL: "approval-asked", PROMPT: "challenge-asked"}[said]


async def observe(phase: str, fw: MockedFirewall, monkeypatch) -> str:
    if phase == "USER_INPUT":
        agent = FakeAgent()
        message = llm.ChatMessage(role="user", content=[USER_TEXT])
        try:
            await guard(fw).check_user_turn(agent, llm.ChatContext(), message)
        except StopResponse:
            (said,) = agent.session.said
            history = "scrubbed" if message.text_content == REMOVED_PLACEHOLDER else "kept"
            return f"STOPS:{_said_how(said)}+history-{history}"
        assert agent.session.said == []
        if message.text_content == MASKED_USER["redactedText"]:
            return "PROCEEDS+masked"
        assert message.text_content == USER_TEXT
        return "PROCEEDS"

    if phase == "USER_INPUT/typed":
        probe = _Probe().install(monkeypatch)
        agent = T0Agent(firewall=guard(fw))
        ctx = llm.ChatContext()
        message = ctx.add_message(role="user", content=USER_TEXT)
        out = [c async for c in agent.llm_node(ctx, [], ModelSettings())]
        if probe.calls:
            assert out == ["ok"]
            if message.text_content == MASKED_USER["redactedText"]:
                return "PROCEEDS+masked"
            assert message.text_content == USER_TEXT
            return "PROCEEDS"
        history = "scrubbed" if message.text_content == REMOVED_PLACEHOLDER else "kept"
        return f"STOPS:{_said_how(''.join(out))}+history-{history}"

    if phase in ("TOOL_CALL", "TOOL_RESULT"):
        RAN.clear()
        person = _ToolChallengeRunner(monkeypatch, answers=[])  # nobody answers in this table
        guarded = guard(fw).guard_tool(lookup_order)
        try:
            output = await guarded(order_id="1042")
        except llm.ToolError:
            assert RAN == []  # the tool did not run
            if person.session.said:
                assert person.session.said == [PROMPT]
                return "STOPS:challenge-asked"
            return "RAISES:ToolError"
        if output == DURESS_TOOL_RESULT and RAN == []:
            assert "TOOL_RESULT" not in fw.phases  # the tool did not run
            return "STOPS:unavailable"
        if output == DURESS_TOOL_RESULT:
            assert RAN == ["1042"]  # the tool ran; its result was withheld
            return "STOPS:result-unavailable"
        assert RAN == ["1042"]  # the tool ran
        if output == "shipped":
            return "PROCEEDS"
        if output == MASKED_RESULT["redactedText"]:
            return "PROCEEDS+masked"
        assert output == WITHHELD_RESULT
        return "STOPS:result-withheld"

    if phase == "FINAL_RESPONSE":
        out = [c async for c in guard(fw).guard_llm_output(_gen(REPLY_TEXT))]
        if out == [REPLY_TEXT]:
            return "PROCEEDS"
        if out == ["Your order [MASKED] tomorrow."]:
            return "PROCEEDS+masked"
        assert out in ([BLOCKED], [APPROVAL]), out
        return "STOPS:reply-replaced"

    if phase == "TOOL_DEFINITIONS":
        probe = _Probe().install(monkeypatch)
        agent = T0Agent(firewall=guard(fw), tools=[lookup_order, helper])
        ctx = llm.ChatContext()
        ctx.add_message(role="user", content=USER_TEXT)
        out = [c async for c in agent.llm_node(ctx, list(agent.tools), ModelSettings())]
        assert out == ["ok"]
        (offered,) = probe.calls
        if offered == ["lookup_order", "helper"]:
            return "PROCEEDS"
        return "STOPS:all-tools-removed" if not offered else "STOPS:tool-removed"

    if phase == "VOICE":
        heard: list[int] = []

        async def fake_stt_node(agent, audio, model_settings):
            async for frame in audio:
                heard.append(len(bytes(frame.data)))
            return
            yield  # an async generator that transcribes nothing

        monkeypatch.setattr(Agent.default, "stt_node", fake_stt_node)
        agent = T0Agent(firewall=guard(fw))
        frame = rtc.AudioFrame(data=PCM, sample_rate=16000, num_channels=1, samples_per_channel=len(PCM) // 2)
        events = agent.stt_node(_gen(frame), ModelSettings())
        async for _ in events:
            pass
        assert heard == [len(PCM)]  # the audio went through the agent
        assert type(agent).stt_node is Agent.stt_node  # the plugin does not hook audio
        return "NOT_INSPECTED" if not fw.phases else f"INSPECTED:{fw.phases}"

    raise AssertionError(phase)


def _id(row) -> str:
    phase, action, enforced, extra, _, _ = row
    return f"{phase}-{action}-{'enforced' if enforced else 'monitor'}" + (f"-{'+'.join(extra)}" if extra else "")


@pytest.mark.parametrize("row", TABLE, ids=[_id(r) for r in TABLE])
async def test_t0_decision_x_phase(row, monkeypatch, caplog):
    phase, action, enforced, extra, expected, _note = row
    wire_phase = phase.split("/")[0]
    answer = {"action": action, "enforced": enforced, **(extra or {})}
    caplog.set_level(logging.ERROR, logger="livekit.plugins.autessa")
    async with MockedFirewall({wire_phase: answer}) as fw:
        outcome = await observe(phase, fw, monkeypatch)
        if any("check failed" in r.getMessage() for r in caplog.records):
            outcome += "(check-failed)"
        assert outcome == expected
        if expected != "NOT_INSPECTED":
            assert fw.phases.count(wire_phase) == 1


@pytest.mark.parametrize("row", CHALLENGE_FOLLOWUP, ids=[f"{p}-{s}" for p, s, _ in CHALLENGE_FOLLOWUP])
async def test_t0_challenge_followup(row, monkeypatch):
    phase, status, expected = row
    answer = {"action": "CHALLENGE", "enforced": True, **CHALLENGE}
    async with MockedFirewall({phase: answer}, verify_status=status) as fw:
        g = guard(fw)
        agent = FakeAgent()
        if phase == "TOOL_CALL":
            RAN.clear()
            person = _ToolChallengeRunner(monkeypatch, answers=["harbor"])
            try:
                output = await g.guard_tool(lookup_order)(order_id="1042")
            except llm.ToolError:
                output = None
            assert person.session.said == [PROMPT]  # the prompt is read, as for a message
            assert [v["challengeId"] for v in fw.verified] == ["ch_t0"]
            assert person.messages[0].text_content == REMOVED_PLACEHOLDER  # the answer never stays in history
            if output == "shipped":
                assert RAN == ["1042"] and fw.phases == ["TOOL_CALL", "TOOL_RESULT"]  # no second TOOL_CALL
                outcome = "PROCEEDS"
            else:
                assert RAN == [] and fw.phases == ["TOOL_CALL"]
                outcome = "STOPS:tool-not-run"
            assert outcome == expected
            return
        with pytest.raises(StopResponse):
            await g.check_user_turn(agent, llm.ChatContext(), llm.ChatMessage(role="user", content=[USER_TEXT]))
        assert agent.session.said == [PROMPT]
        fw.answers = {}  # from here on every inspect answers ALLOW
        answer_msg = llm.ChatMessage(role="user", content=["harbor"])
        try:
            await g.check_user_turn(agent, llm.ChatContext(), answer_msg)
        except StopResponse:
            pass
        assert [v["challengeId"] for v in fw.verified] == ["ch_t0"]
        assert answer_msg.text_content == REMOVED_PLACEHOLDER  # the answer never stays in history
        if agent.session.replies == [{"user_input": USER_TEXT}]:
            assert agent.session.said[1:] == [VERIFIED]
            # The replayed request is let through without another inspect call.
            before = len(fw.phases)
            await g.check_user_turn(agent, llm.ChatContext(), llm.ChatMessage(role="user", content=[USER_TEXT]))
            assert len(fw.phases) == before
            outcome = "PROCEEDS"
        else:
            assert agent.session.replies == [] and agent.session.said[1:] == [FAILED]
            outcome = "STOPS:model-not-called"
        assert outcome == expected
