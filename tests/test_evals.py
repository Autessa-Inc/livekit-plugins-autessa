# Copyright 2026 Autessa, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Tests for the call grader: transcript from LiveKit chat items, grade on close."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
import respx
from livekit.agents import llm

from autessa.evals import AsyncEvals, turn
from livekit.plugins.autessa import AutessaCallGrader, grade_transcript, transcript_turns

BASE = "https://api.test"
GRADED = {"passed": True, "expectedOutcomeVerdict": {"rating": "MET", "justification": "Status given."}}
INSTRUCTIONS = "You help customers with their orders."


def chat() -> llm.ChatContext:
    ctx = llm.ChatContext.empty()
    ctx.add_message(role="system", content=INSTRUCTIONS)
    ctx.add_message(role="user", content="Where is order 1042?")
    ctx.insert(llm.FunctionCall(call_id="c1", name="lookup_order", arguments='{"order_id": "1042", "rush": true}'))
    ctx.insert(llm.FunctionCallOutput(call_id="c1", name="lookup_order", output="Ships tomorrow.", is_error=False))
    ctx.add_message(role="assistant", content="It ships tomorrow.")
    ctx.add_message(role="user", content="  ")  # empty: skipped
    return ctx


TURNS = [
    {"role": "USER", "content": "Where is order 1042?"},
    {"role": "TOOL_CALL", "content": "", "toolName": "lookup_order", "arguments": {"order_id": "1042", "rush": "true"}},
    {"role": "TOOL_RESULT", "content": "", "toolName": "lookup_order", "result": "Ships tomorrow."},
    {"role": "ASSISTANT", "content": "It ships tomorrow."},
]


def test_transcript_turns_from_chat_context():
    assert transcript_turns(chat()) == TURNS
    assert transcript_turns(chat(), include_tools=False) == [TURNS[0], TURNS[3]]
    assert transcript_turns([turn("USER", "Hi")]) == [{"role": "USER", "content": "Hi"}]


async def test_grade_transcript_sends_the_turns():
    with respx.mock() as router:
        route = router.post(f"{BASE}/clients/evaluations/grade").mock(return_value=httpx.Response(200, json=GRADED))
        result = await grade_transcript(
            chat(), agent_instructions=INSTRUCTIONS, expected_outcome="The agent gives the order status.",
            evals=AsyncEvals("kid:sec", base_url=BASE),
        )
    body = json.loads(route.calls.last.request.content)
    assert body["agentInstructions"] == INSTRUCTIONS and body["expectedOutcome"] == "The agent gives the order status."
    assert [t["role"] for t in body["turns"]] == ["USER", "TOOL_CALL", "TOOL_RESULT", "ASSISTANT"]
    assert body["turns"][1]["toolName"] == "lookup_order"
    assert result.passed and result.expected_outcome_verdict.rating == "MET"
    with pytest.raises(ValueError):
        await grade_transcript([], agent_instructions=INSTRUCTIONS, evals=AsyncEvals("kid:sec", base_url=BASE))


class FakeAgent:
    instructions = llm.Instructions(INSTRUCTIONS) if hasattr(llm, "Instructions") else INSTRUCTIONS


class FakeEvent:
    def __init__(self, **kw):
        self.__dict__.update(kw)


class FakeSession:
    def __init__(self, history=None):
        self.handlers = {}
        self.history = history or llm.ChatContext.empty()
        self.current_agent = FakeAgent()

    def on(self, event, handler):
        self.handlers[event] = handler

    def emit(self, event, ev=None):
        return self.handlers[event](ev)


async def test_attach_collects_turns_and_grades_on_close():
    results = []
    items = chat().items
    with respx.mock() as router:
        route = router.post(f"{BASE}/clients/evaluations/grade").mock(return_value=httpx.Response(200, json=GRADED))
        session = FakeSession()
        grader = AutessaCallGrader(
            external_id="room-1", evals=AsyncEvals("kid:sec", base_url=BASE), on_result=results.append,
        )
        grader.attach(session)
        assert set(session.handlers) == {"conversation_item_added", "function_tools_executed", "close"}
        assert grader.agent_instructions == INSTRUCTIONS  # taken from the current agent
        session.emit("conversation_item_added", FakeEvent(item=items[1]))
        session.emit("function_tools_executed", FakeEvent(function_calls=[items[2]], function_call_outputs=[items[3]]))
        session.emit("conversation_item_added", FakeEvent(item=items[4]))
        session.emit("conversation_item_added", FakeEvent(item=items[4]))  # the same item twice is kept once
        assert grader.turns == TURNS
        session.emit("close", FakeEvent(reason="user_initiated"))
        await asyncio.sleep(0)
        result = await grader.finish()
        again = await grader.finish()
    assert route.call_count == 1 and again is result and results == [result] and grader.result is result
    body = json.loads(route.calls.last.request.content)
    assert body["turns"] == TURNS and body["externalId"] == "room-1"


async def test_attach_picks_up_history_already_there():
    with respx.mock() as router:
        route = router.post(f"{BASE}/clients/evaluations/grade").mock(return_value=httpx.Response(200, json=GRADED))
        grader = AutessaCallGrader(agent_instructions="Custom.", evals=AsyncEvals("kid:sec", base_url=BASE))
        grader.attach(FakeSession(history=chat()))
        await grader.finish()
    body = json.loads(route.calls.last.request.content)
    assert body["agentInstructions"] == "Custom." and body["turns"] == TURNS


async def test_nothing_said_and_grading_errors():
    with respx.mock(assert_all_called=False) as router:
        route = router.post(f"{BASE}/clients/evaluations/grade").mock(return_value=httpx.Response(200, json=GRADED))
        grader = AutessaCallGrader(agent_instructions=INSTRUCTIONS, evals=AsyncEvals("kid:sec", base_url=BASE))
        assert await grader.finish() is None
        assert route.call_count == 0 and "nothing to grade" in grader.error
    errors = []
    with respx.mock() as router:
        router.post(f"{BASE}/clients/evaluations/grade").mock(return_value=httpx.Response(400, json={"errors": ["Bad turns"]}))
        grader = AutessaCallGrader(
            agent_instructions=INSTRUCTIONS, evals=AsyncEvals("kid:sec", base_url=BASE), on_error=errors.append,
        )
        for item in chat().items:
            grader.add_item(item)
        assert await grader.finish() is None
    assert len(errors) == 1 and "Bad turns" in grader.error


class BrokenEvals:
    """Grading blows up with something that isn't an Autessa error."""

    def __init__(self, delay=0.0):
        self.delay = delay
        self.closed = False

    async def grade(self, *a, **kw):
        await asyncio.sleep(self.delay)
        raise RuntimeError("unexpected")

    async def aclose(self):
        self.closed = True


async def test_finish_never_hangs_when_grading_raises():
    errors = []
    grader = AutessaCallGrader(agent_instructions=INSTRUCTIONS, evals=BrokenEvals(delay=0.01), on_error=errors.append)
    for item in chat().items:
        grader.add_item(item)
    first, second = await asyncio.wait_for(asyncio.gather(grader.finish(), grader.finish()), timeout=2)
    assert first is None and second is None
    assert "unexpected" in grader.error and len(errors) == 1


async def test_finish_never_hangs_when_the_first_caller_is_cancelled():
    grader = AutessaCallGrader(agent_instructions=INSTRUCTIONS, evals=BrokenEvals(delay=5))
    for item in chat().items:
        grader.add_item(item)
    first = asyncio.ensure_future(grader.finish())
    await asyncio.sleep(0.01)
    first.cancel()
    assert await asyncio.wait_for(grader.finish(), timeout=2) is None


async def test_a_failing_callback_does_not_break_finish():
    def boom(_):
        raise RuntimeError("callback")

    grader = AutessaCallGrader(agent_instructions=INSTRUCTIONS, evals=BrokenEvals(), on_error=boom)
    for item in chat().items:
        grader.add_item(item)
    assert await grader.finish() is None
