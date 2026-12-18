# Copyright 2026 Autessa, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Plays one turn of a real AgentSession against a stand-in for the Autessa server."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx
from livekit.agents import AgentSession, function_tool, llm
from livekit.agents.types import DEFAULT_API_CONNECT_OPTIONS

from autessa.firewall import AsyncFirewall
from autessa.firewall.testing import ScenarioServer
from livekit.plugins.autessa import AutessaFirewall, AutessaFirewallAgent
from livekit.plugins.autessa.firewall import _ToolChallenge

HELLO = "Hello there."
REPLY = "The model's reply."


@dataclass
class Played:
    """What happened in the turn."""

    said: list[str] = field(default_factory=list)
    """What the agent said."""
    asked: list[str] = field(default_factory=list)
    """The messages of the person that the model saw, per request."""
    offered: list[str] | None = None
    """The tools the model was given. None when it wasn't called."""
    ran: list[str] = field(default_factory=list)
    """The tools that ran."""
    outputs: list[str] = field(default_factory=list)
    """What the model got as tool results."""
    kept: list[str] = field(default_factory=list)
    """The person's messages in the history afterwards."""


class _Stream(llm.LLMStream):
    async def _run(self) -> None:
        model: _Model = self._llm  # type: ignore[assignment]
        items = self.chat_ctx.items
        seen = model.played
        seen.asked = [i.text_content or "" for i in items if i.type == "message" and i.role == "user"]
        if seen.offered is None:
            seen.offered = [t.info.name for t in self._tools]
        seen.outputs = [i.output for i in items if i.type == "function_call_output"]
        delta = llm.ChoiceDelta(role="assistant", content=model.reply)
        if model.call and not seen.outputs:
            call = llm.FunctionToolCall(name=model.call, arguments=json.dumps(model.args), call_id="call_1")
            delta = llm.ChoiceDelta(role="assistant", tool_calls=[call])
        self._event_ch.send_nowait(llm.ChatChunk(id="c", delta=delta))


class _Model(llm.LLM):
    """Asks for the tool once, if there is one to call, then answers."""

    def __init__(self, played: Played, reply: str, call: str | None, args: Any) -> None:
        super().__init__()
        self.played, self.reply, self.call, self.args = played, reply, call, args

    def chat(self, *, chat_ctx, tools=None, conn_options=DEFAULT_API_CONNECT_OPTIONS, **kw):
        return _Stream(self, chat_ctx=chat_ctx, tools=tools or [], conn_options=conn_options)


def _tool(name: str, description: str, played: Played, output: Any) -> Any:
    async def run(raw_arguments: dict[str, object]) -> Any:
        played.ran.append(name)
        return output

    schema = {"name": name, "description": description, "parameters": {"type": "object", "properties": {}}}
    return function_tool(run, raw_schema=schema)


async def _until(done: Callable[[], bool]) -> None:
    for _ in range(2500):
        if done():
            return
        await asyncio.sleep(0.002)
    raise AssertionError("it never happened")


async def play(server: ScenarioServer, send: dict[str, Any], **options: Any) -> Played:
    """One turn in which ``send`` (an inspect request) comes up: the message, reply, tools, tool call or result.

    A question asked during a tool call is answered with "harbor".
    """
    phase, played = send["phase"], Played()
    name = send.get("toolName")
    tools = {t["name"]: _tool(t["name"], t.get("description") or "A tool.", played, "ok") for t in send.get("tools") or []}
    if name:
        tools[name] = _tool(name, "A tool.", played, send.get("result", "ok"))
    model = _Model(played, send["text"] if phase == "FINAL_RESPONSE" else REPLY, name, send.get("args") or {})
    client = AsyncFirewall("k:s", max_attempts=1, http_client=httpx.AsyncClient(transport=server.transport))
    agent = AutessaFirewallAgent(
        instructions="x", tools=list(tools.values()), firewall=AutessaFirewall(firewall=client, timeout=None, **options)
    )
    async with AgentSession(llm=model) as session:
        session.on("conversation_item_added", lambda ev: getattr(ev.item, "role", None) == "assistant" and played.said.append(ev.item.text_content))
        await session.start(agent)
        turn = asyncio.ensure_future(session.run(user_input=send["text"] if phase == "USER_INPUT" else HELLO))
        while not turn.done() and not isinstance(session.current_agent, _ToolChallenge):
            await asyncio.sleep(0.002)
        if isinstance(question := session.current_agent, _ToolChallenge):
            await _until(lambda: question.prompt in played.said)
            with contextlib.suppress(llm.StopResponse):
                await question.on_user_turn_completed(llm.ChatContext(), llm.ChatMessage(role="user", content=["harbor"]))
            await _until(lambda: played.said[-1] == model.reply)
        await asyncio.wait_for(turn, 5)
        played.kept = [i.text_content or "" for i in agent.chat_ctx.items if i.type == "message" and i.role == "user"]
    await client.aclose()
    return played
