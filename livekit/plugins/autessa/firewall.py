# Copyright 2026 Autessa, Inc.
# SPDX-License-Identifier: Apache-2.0
"""The Autessa AI Application Firewall for LiveKit Agents."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import enum
import functools
import hashlib
import inspect
import json
import uuid
from collections.abc import AsyncIterable, AsyncIterator, Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from livekit.agents import Agent, AgentTask, RunContext, llm
from livekit.agents.llm import StopResponse

from autessa.core import AutessaError
from autessa.firewall import (
    DEFAULT_SAFE_REPLY,
    AsyncFirewall,
    Decision,
    InspectResult,
    check_conversation_id,
    decide,
    fail_mode_applies,
    withheld_tool_names,
)

from .log import logger

__all__ = ["AutessaFirewall", "AutessaFirewallAgent", "tool_definitions_from"]

DEFAULT_VERIFIED_MESSAGE = "Thanks, you're verified."
DEFAULT_CHALLENGE_PROMPT = "Before I go on, I need to verify you."

#: A check that couldn't be made: what it guards is stopped, as for a BLOCK.
_UNCHECKED = InspectResult.model_validate({"action": "BLOCK", "enforced": True, "reasons": ["FIREWALL_ERROR"]})
#: What stays in the history in place of a stopped message, or of the answer to a challenge.
REMOVED_PLACEHOLDER = decide(_UNCHECKED, phase="USER_INPUT").tombstone or "[message removed by policy]"

Callback = Callable[..., Awaitable[None] | None]


def _schema_for(tool: Any) -> dict[str, Any]:
    raw = getattr(getattr(tool, "info", None), "raw_schema", None)
    if isinstance(raw, dict):
        return dict(raw.get("parameters") or {})
    try:
        from livekit.agents.llm.utils import function_arguments_to_pydantic_model

        return function_arguments_to_pydantic_model(tool).model_json_schema()
    except Exception:  # noqa: BLE001 - a schema we can't build is reported as empty
        return {"type": "object"}


def tool_definitions_from(tools: Sequence[Any], *, server: str | None = None) -> list[dict[str, Any]]:
    """Turn LiveKit function tools into firewall tool definitions ``{name, description, inputSchema}``."""
    out: list[dict[str, Any]] = []
    for tool in tools or []:
        info = getattr(tool, "info", None)
        if info is not None and getattr(info, "name", None):
            raw = getattr(info, "raw_schema", None)
            description = (raw or {}).get("description") if isinstance(raw, dict) else getattr(info, "description", None)
            d = {"name": info.name, "description": description or "", "inputSchema": _schema_for(tool)}
        elif isinstance(tool, dict) and tool.get("name"):
            d = {
                "name": tool["name"],
                "description": tool.get("description") or "",
                "inputSchema": dict(tool.get("parameters") or tool.get("input_schema") or tool.get("inputSchema") or {}),
            }
        else:
            continue  # provider tools and toolsets carry no definition we can check
        if server:
            d["server"] = server
        out.append(d)
    return out


def _chunk_text(chunk: Any) -> str:
    if isinstance(chunk, str):
        return chunk
    delta = getattr(chunk, "delta", None)
    return (getattr(delta, "content", None) or "") if delta is not None else ""


async def _maybe_await(value: Any) -> Any:
    return await value if inspect.isawaitable(value) else value


def _json_default(value: Any) -> Any:
    """Plain JSON for what a typed tool can receive: pydantic models, dataclasses and enums keep their fields."""
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        return dump(mode="json")
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return dataclasses.asdict(value)
    if isinstance(value, enum.Enum):
        return value.value
    if isinstance(value, (set, frozenset)):
        return list(value)
    return str(value)


def _jsonable(value: Any) -> Any:
    try:
        return json.loads(json.dumps(value, default=_json_default))
    except (TypeError, ValueError):
        return str(value)


def _call_arguments(tool: Any, args: tuple[Any, ...], kwargs: dict[str, Any], *, raw: bool) -> dict[str, Any]:
    """The arguments a tool call runs with, by parameter name, for the TOOL_CALL check.

    LiveKit binds the model's arguments to the tool's signature and calls the
    tool with most of them positionally, so they are bound back to the same
    signature here. Parameters left out get their defaults (what the tool runs
    with), the ``RunContext`` LiveKit passes in is left out, and a raw-schema
    tool's arguments are its ``raw_arguments`` dict as the model sent it.
    """
    try:
        bound = inspect.signature(tool).bind(*args, **kwargs)
        bound.apply_defaults()
    except (TypeError, ValueError):  # the call doesn't fit the tool; check what can be named
        named: dict[str, Any] = dict(kwargs)
    else:
        named = {}
        for param_name, value in bound.arguments.items():
            kind = bound.signature.parameters[param_name].kind
            if kind is inspect.Parameter.VAR_KEYWORD:
                named.update(value)
            elif kind is inspect.Parameter.VAR_POSITIONAL:
                if value:
                    named[param_name] = list(value)
            else:
                named[param_name] = value
    named = {k: v for k, v in named.items() if not isinstance(v, RunContext)}
    if raw:
        given = named.get("raw_arguments")
        if not isinstance(given, dict):
            given = next((v for v in [*named.values(), *args] if isinstance(v, dict)), {})
        return given
    return named


def _tool_name(tool: Any) -> str | None:
    info = getattr(tool, "info", None)
    name = getattr(info, "name", None)
    if name:
        return str(name)
    if isinstance(tool, dict) and tool.get("name"):
        return str(tool["name"])
    return None


def _redacted(result: InspectResult) -> str | None:
    """The checked text with personal data masked, to use in place of the original.

    None when the server masked nothing, and in monitor mode (``enforced`` False),
    where nothing is changed.
    """
    if result.enforced is False:
        return None
    return result.redacted_text


def _tool_text(d: Decision, phase: str) -> str:
    """What the model gets as the tool's result when its call or result is stopped."""
    return d.tool_result or decide(_UNCHECKED, phase=phase).tool_result or ""


def _without_text(chunk: Any) -> Any:
    """A held chunk with its text taken out (its tool calls kept), or None when it carries nothing else."""
    if isinstance(chunk, str):
        return None
    delta = getattr(chunk, "delta", None)
    if delta is None or not getattr(delta, "tool_calls", None):
        return None
    return chunk.model_copy(update={"delta": delta.model_copy(update={"content": None})})


def _last_user_message(chat_ctx: Any) -> Any:
    for item in reversed(list(getattr(chat_ctx, "items", None) or [])):
        if getattr(item, "type", None) == "message" and getattr(item, "role", None) == "user":
            return item
    return None


def _spoken_turn_not_finished() -> bool:
    """True when ``llm_node`` runs for a spoken turn before ``on_user_turn_completed`` has seen it.

    That is LiveKit's preemptive generation (on by default): it starts a reply on
    the transcript so far, which can be only part of what the person says, and
    the turn's final message reaches ``on_user_turn_completed`` afterwards as a
    different message. Spoken turns run with ``audio`` input; typed ones
    (``generate_reply(user_input=...)``, text from the room) with ``text``.
    """
    try:
        from livekit.agents.voice.agent_activity import _SpeechHandleContextVar
    except ImportError:  # pragma: no cover - a LiveKit without it can't say; treat the turn as typed
        return False
    handle = _SpeechHandleContextVar.get(None)
    return getattr(getattr(handle, "input_details", None), "modality", None) == "audio"


@dataclass
class _Outcome:
    """What to do with one user message: go ahead, or stop and say something."""

    stop: bool = False
    say: list[str] = field(default_factory=list)
    #: What the history keeps in place of a stopped message.
    tombstone: str = REMOVED_PLACEHOLDER
    #: The message to answer now that the person is verified.
    replay: str | None = None
    #: The message with personal data masked, to pass on in place of the original.
    redacted: str | None = None


@dataclass
class _Waiting:
    """A user message that waits for the answer to a challenge."""

    challenge_id: str
    text: str
    #: What the agent says when the person doesn't pass.
    reply: str


class AutessaFirewall:
    """Checks a LiveKit Agents conversation with the Autessa firewall.

    The easy way is :class:`AutessaFirewallAgent`. To wire it into your own
    ``Agent``, call :meth:`check_user_turn` from ``on_user_turn_completed``,
    call :meth:`check_typed_turn` and wrap the LLM output with
    :meth:`guard_llm_output` in ``llm_node``, and call :meth:`check_tools` and
    :meth:`guard_tools` in ``on_enter``.

    In monitor mode (``enforced`` False in the result) nothing is stopped or
    withheld; every check is still recorded and reported to ``on_result``.

    Args:
        session_id: Your conversation id: one per call, never used again. A
            random one is made when it is left out. Don't pass a room name
            that is used for more than one call; ``await ctx.room.sid`` is
            unique. An id the firewall can't use (a placeholder, or too short
            or long) raises ``ValidationError`` here.
        firewall: An ``AsyncFirewall``; otherwise one is made from ``api_key``
            (or ``AUTESSA_API_KEY``), ``policy_name``, ``session_secret`` and
            ``session_environment``.
        session_secret: Signs the session id here instead of asking Autessa
            for a signed one (or ``AUTESSA_SESSION_SECRET``).
        session_environment: ``PRODUCTION`` or ``SANDBOX``, when your key can
            use more than one.
        subject_id: Your stable id for the person, sent with every check.
            Nobody can be verified without it.
        blocked_message: What the agent says instead of a stopped message or
            reply when the server sends no reply of its own.
        verified_message: What the agent says when the person passes a
            challenge on a message. ``None`` says nothing.
        check_output: Also check the agent's replies (holds each reply until
            the LLM finishes it).
        tool_server: The name of the MCP server the tools come from, sent with
            their definitions, calls and results. Leave it out for tools of
            your own app.
        gated_tools: Names of the tools that need a verified person.
        sensitive_tools: Names of the tools that return sensitive records.
        tool_types: The kind of each tool, for example
            ``{"send_invoice": "SEND_EMAIL"}``. These three can only add
            protection: when your policy has a setting for the tool, the
            policy's is used.
        fail_open: What happens when Autessa can't be reached, is overloaded,
            fails, or takes longer than ``timeout``: the step goes ahead
            (True) or is stopped (False, the default). Any other failed check
            stops the step even with True: a refused key, session or request,
            an answer that isn't a verdict, or the second check after the
            person passed a challenge.
        timeout: Seconds to wait for each firewall check (default 3, so a slow
            check never leaves a caller in silence for long). ``None`` waits
            as long as the client does.
        challenge_tool_calls: When a tool call needs the person to verify, ask
            them by voice, the same way as for a message (True, the default).
            False stops the call without asking.
        on_result: Called with ``(phase, result)`` after every check.
    """

    def __init__(
        self,
        *,
        session_id: str | None = None,
        firewall: AsyncFirewall | None = None,
        api_key: str | None = None,
        policy_name: str | None = None,
        session_secret: str | None = None,
        session_environment: Literal["PRODUCTION", "SANDBOX"] | None = None,
        subject_id: str | None = None,
        blocked_message: str = DEFAULT_SAFE_REPLY,
        verified_message: str | None = DEFAULT_VERIFIED_MESSAGE,
        check_output: bool = True,
        tool_server: str | None = None,
        gated_tools: Collection[str] = (),
        sensitive_tools: Collection[str] = (),
        tool_types: Mapping[str, str] | None = None,
        fail_open: bool = False,
        timeout: float | None = 3.0,
        challenge_tool_calls: bool = True,
        on_result: Callback | None = None,
    ) -> None:
        if timeout is not None and timeout <= 0:
            raise ValueError("timeout must be more than 0, or None.")
        self.session_id = str(uuid.uuid4()) if session_id is None else check_conversation_id(session_id)
        self._owns_client = firewall is None
        self.firewall = firewall or AsyncFirewall(
            api_key, policy_name=policy_name, session_secret=session_secret, session_environment=session_environment
        )
        self.timeout = timeout
        self.subject_id = subject_id
        self.blocked_message = blocked_message
        self.verified_message = verified_message
        self.check_output = check_output
        self.tool_server = tool_server
        self.gated_tools = frozenset(gated_tools)
        self.sensitive_tools = frozenset(sensitive_tools)
        self.tool_types = dict(tool_types or {})
        self.fail_open = fail_open
        self.challenge_tool_calls = challenge_tool_calls
        self.on_result = on_result
        #: Tool names the last TOOL_DEFINITIONS check said to withhold.
        self.withheld_tools: set[str] = set()
        self._waiting: _Waiting | None = None
        self._tools_fingerprint: str | None = None
        self._checked_messages: set[str] = set()
        self._background: set[asyncio.Task[Any]] = set()
        self._tools_lock = asyncio.Lock()

    async def start_session(self) -> None:
        """Get the signed session id ahead of the first check, so the person's first message doesn't wait for it.

        An error is left to that check, which tries again.
        """
        with contextlib.suppress(AutessaError, asyncio.TimeoutError):
            await asyncio.wait_for(self.firewall.sessions.get(self.session_id, self.subject_id), timeout=self.timeout)

    async def inspect(self, phase: str, **fields: Any) -> InspectResult:
        """Run one check. One that can't be made is logged and becomes BLOCK.

        With ``fail_open=True`` it becomes ALLOW instead, but only when Autessa
        couldn't be reached, timed out, was overloaded or failed.
        """
        return await self._inspect(phase, self.fail_open, **fields)

    async def _inspect_again(self, phase: str, **fields: Any) -> InspectResult:
        """Check a step again after the person passed. Passing alone never runs it, so ``fail_open`` doesn't apply."""
        return await self._inspect(phase, False, **fields)

    async def _inspect(self, phase: str, fail_open: bool, **fields: Any) -> InspectResult:
        try:
            result = await asyncio.wait_for(
                self.firewall.inspect(self.session_id, phase, subject_id=self.subject_id, **fields),  # type: ignore[arg-type]
                timeout=self.timeout,
            )
        except (AutessaError, ValueError, asyncio.TimeoutError) as err:
            passes = fail_open and fail_mode_applies(err)
            why = str(err) or "no answer in time."
            logger.error(
                "Autessa firewall check failed (%s): %s The step %s.", phase, why, "goes ahead" if passes else "is stopped"
            )
            result = _UNCHECKED.model_copy(update={"action": "ALLOW"}) if passes else _UNCHECKED
        if self.on_result is not None:
            await _maybe_await(self.on_result(phase, result))
        return result

    def _reply(self, result: InspectResult, d: Decision) -> str:
        """What the person hears instead of a stopped message or reply."""
        sent = d.reply if result.safe_reply or d.reply != DEFAULT_SAFE_REPLY else None
        return sent or self.blocked_message

    async def _verify_answer(self, challenge_id: str, answer: str) -> str:
        """Send a challenge answer straight to verify, and return its status.

        The answer goes only to the firewall, never to the model or a log. A
        verify call that fails or times out counts as ``FAILED``.
        """
        try:
            verdict = await asyncio.wait_for(
                self.firewall.challenge.verify(challenge_id, answer, transcript=answer), timeout=self.timeout
            )
        except (AutessaError, ValueError, asyncio.TimeoutError) as err:
            # Not the error's message: it could quote the answer.
            logger.error("Autessa challenge check failed: %s", getattr(err, "code", None) or type(err).__name__)
            return "FAILED"
        return verdict.status or "FAILED"

    async def _screen(self, text: str, *, early: bool = False) -> _Outcome:
        """Check one user message (or a challenge answer) and decide what happens.

        ``early`` is a spoken turn checked before it ends (LiveKit's preemptive
        generation): nobody can be asked to verify yet, because the turn's
        final message would be taken as the answer.
        """
        if self._waiting and not early:
            return await self._answered(self._waiting, text)
        result = await self.inspect("USER_INPUT", text=text)
        d = decide(result, phase="USER_INPUT", can_verify=not early)
        if d.proceed:
            return _Outcome(redacted=_redacted(result))
        stopped = decide(result, phase="USER_INPUT")
        reply = self._reply(result, stopped)
        if d.hold and d.hold.id:
            self._waiting = _Waiting(d.hold.id, text, reply)
            reply = self._prompt(result)
        return _Outcome(stop=True, say=[reply], tombstone=stopped.tombstone or REMOVED_PLACEHOLDER)

    async def _answered(self, waiting: _Waiting, answer: str) -> _Outcome:
        """Verify the answer. After a pass, check the message it guards again: only that answer counts."""
        status = await self._verify_answer(waiting.challenge_id, answer)
        if status == "PENDING":
            return _Outcome(stop=True)
        self._waiting = None
        if status != "PASSED":
            return _Outcome(stop=True, say=[waiting.reply])
        result = await self._inspect_again("USER_INPUT", text=waiting.text)
        d = decide(result, phase="USER_INPUT")
        say = [self.verified_message] if self.verified_message else []
        if not d.proceed:
            return _Outcome(stop=True, say=[*say, self._reply(result, d)])
        return _Outcome(stop=True, say=say, replay=_redacted(result) or waiting.text)

    @staticmethod
    def _prompt(result: InspectResult) -> str:
        return (result.challenge.prompt if result.challenge else None) or DEFAULT_CHALLENGE_PROMPT

    async def _answer_now(self, agent: Agent, text: str) -> None:
        """Have the agent answer a message that has been checked already."""
        message = llm.ChatMessage(role="user", content=[text])
        self._checked_messages.add(message.id)
        await _maybe_await(agent.session.generate_reply(user_input=message))

    async def check_user_turn(self, agent: Agent, turn_ctx: llm.ChatContext, new_message: llm.ChatMessage) -> None:
        """Check what the user just said. Call it from ``Agent.on_user_turn_completed``.

        When the message is stopped, the agent says the right reply, the
        message's text is replaced in the chat history, and ``StopResponse`` is
        raised so the LLM does not answer it. When it goes ahead and the
        firewall masked personal data in it (``redacted_text``), the masked text
        replaces the original, so the LLM never sees what was masked.
        """
        if getattr(new_message, "id", None):
            self._checked_messages.add(new_message.id)
        text = new_message.text_content or ""
        if not text.strip():
            return
        outcome = await self._screen(text)
        if not outcome.stop:
            if outcome.redacted:
                new_message.content = [outcome.redacted]
            return
        new_message.content = [outcome.tombstone]  # stopped messages and answers never stay in the history
        try:
            for line in outcome.say:
                await _maybe_await(agent.session.say(line))
            if outcome.replay:
                await self._answer_now(agent, outcome.replay)
        except RuntimeError as err:  # the session closed: the caller hung up during the check
            logger.info("Autessa firewall had no session left to answer in: %s", err)
        raise StopResponse()

    async def check_typed_turn(self, agent: Agent | None, chat_ctx: llm.ChatContext) -> str | None:
        """Check the newest user message in ``chat_ctx`` if no check has seen it yet.

        Typed input (``session.generate_reply(user_input=...)``, text from the
        room) does not go through ``on_user_turn_completed``, so call this at
        the top of ``llm_node``. Returns the reply to give instead of calling
        the LLM, or None to go ahead. A stopped message's text is replaced in
        ``chat_ctx`` (the same message object the agent keeps in its history),
        so the LLM never sees it on a later turn; a message that goes ahead with
        personal data masked (``redacted_text``) is passed on masked.

        A spoken turn can reach ``llm_node`` before ``on_user_turn_completed``
        (LiveKit's preemptive generation). While a challenge waits for its
        answer, such a turn is not sent to verify and the LLM is not called
        (an empty reply is returned): the answer is verified once, from
        ``check_user_turn``, with everything the person said.
        """
        message = _last_user_message(chat_ctx)
        if message is None:
            return None
        message_id = getattr(message, "id", None)
        if message_id and message_id in self._checked_messages:
            return None
        if message_id:
            self._checked_messages.add(message_id)
        text = message.text_content or ""
        if not text.strip():
            return None
        early = _spoken_turn_not_finished()
        if early and self._waiting:
            message.content = [REMOVED_PLACEHOLDER]
            return ""  # the challenge answer: verified when the turn ends, never given to the LLM
        outcome = await self._screen(text, early=early)
        if not outcome.stop:
            if outcome.redacted:
                message.content = [outcome.redacted]
            return None
        message.content = [outcome.tombstone]  # stopped messages and answers never stay in the history
        if outcome.replay and agent is not None:
            task = asyncio.ensure_future(self._answer_now(agent, outcome.replay))
            self._background.add(task)  # keep a reference until it is done
            task.add_done_callback(self._background.discard)
        return " ".join(outcome.say)

    async def guard_llm_output(self, stream: AsyncIterable[Any] | Any) -> AsyncIterator[Any]:
        """Hold the LLM's reply until it ends, check it as FINAL_RESPONSE, then pass it on (or replace it).

        A stopped reply is never spoken: the policy's reply is, else
        ``blocked_message``. When the firewall masked personal data in the
        reply (``redacted_text``), the masked text is spoken in place of the
        original (tool calls in the reply are kept).
        """
        stream = await _maybe_await(stream)
        if stream is None:
            return
        if isinstance(stream, (str, llm.ChatChunk)):
            stream = _single(stream)
        if not self.check_output:
            async for chunk in stream:
                yield chunk
            return
        held: list[Any] = []
        text: list[str] = []
        async for chunk in stream:
            held.append(chunk)
            text.append(_chunk_text(chunk))
        reply = "".join(text)
        if not reply.strip():
            for chunk in held:
                yield chunk
            return
        result = await self.inspect("FINAL_RESPONSE", text=reply)
        d = decide(result, phase="FINAL_RESPONSE")
        if not d.proceed:
            yield self._reply(result, d)
            return
        redacted = _redacted(result)
        if redacted:
            yield redacted
            for chunk in held:
                rest = _without_text(chunk)
                if rest is not None:
                    yield rest
            return
        for chunk in held:
            yield chunk

    async def check_tools(self, tools: Sequence[Any]) -> InspectResult | None:
        """Check tool definitions (TOOL_DEFINITIONS) when they change. Returns the result, or None if unchanged.

        :attr:`withheld_tools` is then the names to withhold: the tools the
        firewall names, all of them only when it stops and names none, and
        none in monitor mode.
        """
        defs = tool_definitions_from(tools, server=self.tool_server)
        if not defs:
            return None
        fp = hashlib.sha256(json.dumps(defs, sort_keys=True, default=str).encode()).hexdigest()
        async with self._tools_lock:  # callers at the same time share one check
            if fp == self._tools_fingerprint:
                return None
            result = await self.inspect("TOOL_DEFINITIONS", tools=defs)
            self.withheld_tools = withheld_tool_names(result, defs)
            self._tools_fingerprint = fp
            return result

    def guard_tool(self, tool: Any) -> Any:
        """Wrap a LiveKit function tool so each call is checked (TOOL_CALL) and each result too (TOOL_RESULT).

        A stopped call never runs the tool; the model gets the decision's short
        text as the tool's result. One that waits for an admin's approval says
        so: once approved, the same call made again runs. A call that needs the
        person to verify waits while the agent asks them, the same way as for a
        message. If they pass, the call is checked again and only the new
        answer counts. A stopped result is replaced with a short text too, and
        one in which the firewall masked personal data (``redacted_text``) is
        given to the model masked. A call to a tool in :attr:`withheld_tools`
        is stopped without a check (it waits for a tool-definitions check still
        in flight). Other tools are returned as is.
        """
        info = getattr(tool, "info", None)
        name = getattr(info, "name", None)
        if not name or getattr(tool, "_autessa_guarded", False) or not callable(tool):
            return tool
        raw = isinstance(tool, llm.RawFunctionTool)

        @functools.wraps(tool)
        async def guarded(*args: Any, **kwargs: Any) -> Any:
            async with self._tools_lock:  # let a definitions check in flight finish first
                withheld = name in self.withheld_tools
            if withheld:
                return _tool_text(decide(_UNCHECKED, phase="TOOL_CALL"), "TOOL_CALL")
            call_args = _jsonable(_call_arguments(tool, args, kwargs, raw=raw))
            d = await self._check_tool_call(name, call_args)
            if not d.proceed:
                return _tool_text(d, "TOOL_CALL")
            output = await _maybe_await(tool(*args, **kwargs))
            result = await self.inspect("TOOL_RESULT", result=_jsonable(output), **self._tool_fields(name))
            d = decide(result, phase="TOOL_RESULT")
            if not d.proceed:
                return _tool_text(d, "TOOL_RESULT")
            return _redacted(result) or output

        wrapped = type(tool)(guarded, info)
        wrapped._autessa_guarded = True  # type: ignore[attr-defined]
        return wrapped

    def _tool_fields(self, name: str) -> dict[str, Any]:
        """The tool's name and what the settings say about it, for TOOL_CALL and TOOL_RESULT."""
        fields: dict[str, Any] = {"tool_name": name}
        if self.tool_server:
            fields["tool_server"] = self.tool_server
        if name in self.tool_types:
            fields["tool_type"] = self.tool_types[name]
        if name in self.gated_tools:
            fields["tool_gated"] = True
        if name in self.sensitive_tools:
            fields["tool_disclosure"] = {"sensitive": True}
        return fields

    async def _check_tool_call(self, name: str, args: Any) -> Decision:
        fields = {"args": args, **self._tool_fields(name)}
        result = await self.inspect("TOOL_CALL", **fields)
        d = decide(result, phase="TOOL_CALL", can_verify=self.challenge_tool_calls, can_approve=True)
        if d.hold and d.hold.kind == "VERIFY":
            if d.hold.id and await self._passes_challenge(d.hold.id, self._prompt(result)):
                result = await self._inspect_again("TOOL_CALL", **fields)
            d = decide(result, phase="TOOL_CALL", can_approve=True)
        return d

    async def _passes_challenge(self, challenge_id: str, prompt: str) -> bool:
        """Ask the person to verify from inside a tool call.

        Runs a LiveKit ``AgentTask`` (``_ToolChallenge``), the way LiveKit
        collects input during a tool call. When it can't run (the tool was
        called outside a LiveKit session, or the session is closing), they
        don't pass.
        """
        task = _ToolChallenge(self, challenge_id, prompt)
        try:
            await self._run_challenge_task(task)
        except (RuntimeError, llm.ToolError) as err:
            logger.error("Autessa firewall could not ask for verification at a tool call: %s", err)
            return False
        return task.status == "PASSED"

    async def _run_challenge_task(self, task: _ToolChallenge) -> None:
        await task

    def guard_tools(self, tools: Sequence[Any]) -> list[Any]:
        """:attr:`withheld_tools` left out, and every other function tool wrapped with :meth:`guard_tool`."""
        return [self.guard_tool(t) for t in tools if _tool_name(t) not in self.withheld_tools]

    async def aclose(self) -> None:
        """Close the firewall client this object made. A client you passed in stays open."""
        if self._owns_client:
            self._owns_client = False
            await self.firewall.aclose()


async def _single(item: Any) -> AsyncIterator[Any]:
    yield item


class _ToolChallenge(AgentTask[str]):
    """Asks the person to verify while a tool call waits (a CHALLENGE at TOOL_CALL).

    :meth:`AutessaFirewall.guard_tool` runs it; you don't create it yourself.
    It says the challenge prompt, then sends the person's next turn straight
    to the firewall's verify call. The LLM is never called while it runs, and
    the answer is replaced with ``[message removed by policy]`` in the
    history, so the model never sees it. It completes with the verify status
    (``PASSED``, ``FAILED`` or ``LOCKED``); on ``PENDING`` it waits for the
    next turn.
    """

    def __init__(self, guard: AutessaFirewall, challenge_id: str, prompt: str) -> None:
        super().__init__(instructions="Wait while the person answers a verification question.")
        self._guard = guard
        self._challenge_id = challenge_id
        self.prompt = prompt
        #: The verify status once the task completes (``FAILED`` until then).
        self.status = "FAILED"
        self._answered: set[str] = set()

    async def on_enter(self) -> None:
        self.session.say(self.prompt)

    def _scrub(self, message: Any) -> None:
        message.content = [REMOVED_PLACEHOLDER]
        message_id = getattr(message, "id", None)
        for item in getattr(self._chat_ctx, "items", None) or []:
            if message_id and getattr(item, "id", None) == message_id:
                item.content = [REMOVED_PLACEHOLDER]

    async def _answer(self, message: Any) -> None:
        message_id = getattr(message, "id", None)
        if self.done() or (message_id and message_id in self._answered):
            return
        if message_id:
            self._answered.add(message_id)
        text = message.text_content or ""
        self._scrub(message)  # the answer never stays in the history
        if not text.strip():
            return
        status = await self._guard._verify_answer(self._challenge_id, text)
        if status == "PENDING" or self.done():
            return
        self.status = status
        self.complete(status)

    async def on_user_turn_completed(self, turn_ctx: llm.ChatContext, new_message: llm.ChatMessage) -> None:
        await self._answer(new_message)
        raise StopResponse()

    async def llm_node(self, chat_ctx: llm.ChatContext, tools: list[Any], model_settings: Any) -> AsyncIterator[Any]:
        # Typed input reaches here without on_user_turn_completed. The LLM is never called.
        if _spoken_turn_not_finished():
            # LiveKit's preemptive generation: the transcript so far, maybe only part of the answer.
            # The answer is verified from on_user_turn_completed, once the turn ends.
            return
        message = _last_user_message(chat_ctx)
        if message is not None:
            await self._answer(message)
        return
        yield  # an async generator that says nothing


class AutessaFirewallAgent(Agent):
    """An ``Agent`` guarded by the Autessa firewall. Use it in place of ``Agent``.

    It checks each user turn (spoken or typed) before the LLM answers, checks
    each reply before it is spoken, checks the agent's tool definitions when it
    starts, and checks every tool call and tool result. Only the tools the
    firewall names are withheld; the rest are kept, with their calls checked.
    Pass ``check_tool_calls=False`` to check definitions only.

    When you don't pass ``firewall``, the agent makes its own and closes it
    when the session closes (or on :meth:`aclose`). A firewall you pass in is
    yours to close.

    Example::

        agent = AutessaFirewallAgent(
            instructions="You help customers track orders.",
            firewall=AutessaFirewall(subject_id=caller.identity),
        )
    """

    def __init__(
        self, *, firewall: AutessaFirewall | None = None, check_tool_calls: bool = True, **kwargs: Any
    ) -> None:
        super().__init__(**kwargs)
        self._owns_autessa_firewall = firewall is None
        self.autessa_firewall = firewall or AutessaFirewall()
        self.check_tool_calls = check_tool_calls
        self._close_hooked = False
        self._close_task: asyncio.Task[None] | None = None
        self._tools_check: asyncio.Future[None] | None = None
        if check_tool_calls and isinstance(getattr(self, "_tools", None), list):
            # Guard the tools now: a reply can be scheduled before on_enter runs, and
            # LiveKit gives it the tools as they are at that moment.
            self._tools = [self.autessa_firewall.guard_tool(t) for t in self._tools]

    async def aclose(self) -> None:
        """Close the firewall this agent made (a firewall you passed in stays open)."""
        if self._owns_autessa_firewall:
            self._owns_autessa_firewall = False
            await self.autessa_firewall.aclose()

    def _hook_session_close(self) -> None:
        if self._close_hooked or not self._owns_autessa_firewall:
            return
        try:
            on = getattr(self.session, "on", None)
        except RuntimeError:  # not running in a session
            return
        if callable(on):
            self._close_hooked = True

            def _on_close(*_: Any) -> None:
                self._close_task = asyncio.ensure_future(self.aclose())

            on("close", _on_close)

    async def _check_and_apply_tools(self) -> None:
        guard = self.autessa_firewall
        tools = list(self.tools)
        result = await guard.check_tools(tools)
        if result is not None and guard.withheld_tools:
            kinds = ", ".join(result.finding_kinds or result.reasons or []) or "policy"
            names = ", ".join(sorted(guard.withheld_tools))
            logger.error("Autessa firewall withheld tools: %s (%s).", names, kinds)
        kept = guard.guard_tools(tools) if self.check_tool_calls else [
            t for t in tools if _tool_name(t) not in guard.withheld_tools
        ]
        if kept != tools:
            await self.update_tools(kept)

    async def _tools_checked(self, *, again: bool = False) -> None:
        """Run the tool-definitions check (or wait for the one in flight)."""
        if again or self._tools_check is None:
            self._tools_check = asyncio.ensure_future(self._check_and_apply_tools())
        await asyncio.shield(self._tools_check)

    async def on_enter(self) -> None:
        self._hook_session_close()
        await self._tools_checked(again=True)
        await self.autessa_firewall.start_session()  # already there when tool definitions were checked
        await super().on_enter()

    async def on_user_turn_completed(self, turn_ctx: llm.ChatContext, new_message: llm.ChatMessage) -> None:
        await self.autessa_firewall.check_user_turn(self, turn_ctx, new_message)
        await super().on_user_turn_completed(turn_ctx, new_message)

    async def llm_node(self, chat_ctx: llm.ChatContext, tools: list[Any], model_settings: Any) -> AsyncIterator[Any]:
        instead = await self.autessa_firewall.check_typed_turn(self, chat_ctx)
        if instead is not None:
            if instead:
                yield instead
            return
        # A reply scheduled before on_enter finished still carries the tools from before
        # the check: wait for it, and never show the LLM a withheld tool.
        await self._tools_checked()
        withheld = self.autessa_firewall.withheld_tools
        if withheld:
            tools = [t for t in tools if _tool_name(t) not in withheld]
        async for chunk in self.autessa_firewall.guard_llm_output(Agent.default.llm_node(self, chat_ctx, tools, model_settings)):
            yield chunk
