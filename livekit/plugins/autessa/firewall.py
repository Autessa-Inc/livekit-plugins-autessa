# Copyright 2026 Autessa, Inc.
# SPDX-License-Identifier: Apache-2.0
"""The Autessa AI Application Firewall for LiveKit Agents."""

from __future__ import annotations

import asyncio
import dataclasses
import enum
import functools
import hashlib
import inspect
import json
import uuid
from collections.abc import AsyncIterable, AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from livekit.agents import Agent, AgentTask, RunContext, llm
from livekit.agents.llm import StopResponse

from autessa.core import AutessaError, ConfigError
from autessa.firewall import AsyncFirewall, InspectResult, withheld_tool_names

from .log import logger

__all__ = ["AutessaFirewall", "AutessaFirewallAgent", "tool_definitions_from"]

DEFAULT_BLOCKED_MESSAGE = "Sorry, I can't help with that."
DEFAULT_APPROVAL_MESSAGE = "I need a person to approve that first. Is there anything else I can help with?"
DEFAULT_VERIFIED_MESSAGE = "Thanks, you're verified."
DEFAULT_FAILED_MESSAGE = "Sorry, I couldn't verify you."
REMOVED_PLACEHOLDER = "[message removed by the firewall]"
DEFAULT_TOOL_BLOCKED_MESSAGE = "The Autessa firewall stopped this tool call."
WITHHELD_RESULT = "This tool result was withheld by the Autessa firewall."
#: What the model is told when a tool call or its result is stopped under duress, or when the duress word
#: answers a challenge at a tool call (and what the agent says
#: instead of answering a message the duress word answered): the same answer an Autessa agent gives. No code
#: and no reason, so nothing reveals the duress.
DURESS_TOOL_RESULT = "That isn't available right now."
DEFAULT_CHALLENGE_PROMPT = "Before I go on, I need to verify you."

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


def _setup_problem(err: BaseException) -> bool:
    """True when a failed check is a setup problem, which ``fail_open`` never covers.

    That is no API key or one Autessa rejects (401), a key without the
    permission (403), an account out of credit (402), or a request Autessa
    refuses (400, 422 and other 4xx, such as the 404 of a wrong base URL).
    Only an Autessa that can't answer follows ``fail_open``: no connection, a
    timeout, a 5xx, a rate limit that outlasted the retries, or an answer that
    can't be read.
    """
    if isinstance(err, ConfigError):
        return True
    status = err.status if isinstance(err, AutessaError) else 0
    return 400 <= status < 500 and status not in (408, 429)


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
    replay: str | None = None
    #: The message with personal data masked, to pass on in place of the original.
    redacted: str | None = None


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
        session_id: Your conversation id (for example ``ctx.room.name``).
            LiveKit has no thread id, so a random UUID is made for each
            conversation when it is left out.
        firewall: An ``AsyncFirewall``; otherwise one is made from ``api_key``
            (or ``AUTESSA_API_KEY``) and ``policy_name``.
        subject_id: Your stable id for the user.
        blocked_message: What the agent says instead of blocked text.
        check_output: Also check the agent's replies (holds each reply until
            the LLM finishes it).
        fail_open: When Autessa can't answer a check (it can't be reached,
            fails with a server error, sends an answer that can't be read, or
            takes longer than ``timeout``), let the message through (True) or
            treat it as blocked (False, the default). A setup problem is
            treated as blocked even with True, and logged with what to fix: no
            API key or one Autessa rejects, a key without the firewall
            permission, an account out of credit, or a request Autessa refuses.
        timeout: Seconds to wait for each firewall check (default 3, so a slow
            check never leaves a caller in silence for long). A check that
            takes longer counts as a failed check and follows ``fail_open``.
            ``None`` waits as long as the client does.
        challenge_tool_calls: When a tool call needs the person to verify
            (an enforced CHALLENGE at TOOL_CALL), ask them by voice, the same
            way as for a message, and run the tool only if they pass (True, the
            default). False refuses the call with ``ToolError``, as before.
        on_result: Called with ``(phase, result)`` after every check.
        on_duress: Called with ``(result)`` when the user gives a duress signal.
            The conversation carries on normally; the user is never told. When
            the duress word answers a challenge, it is called with the
            challenge's verify response. The challenge sounds passed, but what
            it guarded doesn't happen: at a tool call the tool doesn't run and
            the model gets only :data:`DURESS_TOOL_RESULT`; on a message the
            agent says the usual ``verified_message``, then
            :data:`DURESS_TOOL_RESULT`, and the message isn't answered. For the
            rest of the session, as in an Autessa agent, a later challenge is
            not asked (the same answer is given instead) and the tool the
            duress challenge guarded never runs. An enforced ``DURESS`` at a
            tool call doesn't run the tool, and at a tool result withholds
            the result; the model gets only :data:`DURESS_TOOL_RESULT`.
    """

    def __init__(
        self,
        *,
        session_id: str | None = None,
        firewall: AsyncFirewall | None = None,
        api_key: str | None = None,
        policy_name: str | None = None,
        subject_id: str | None = None,
        blocked_message: str = DEFAULT_BLOCKED_MESSAGE,
        approval_message: str = DEFAULT_APPROVAL_MESSAGE,
        verified_message: str | None = DEFAULT_VERIFIED_MESSAGE,
        failed_challenge_message: str = DEFAULT_FAILED_MESSAGE,
        check_output: bool = True,
        tool_server: str | None = None,
        fail_open: bool = False,
        timeout: float | None = 3.0,
        tool_blocked_message: str = DEFAULT_TOOL_BLOCKED_MESSAGE,
        challenge_tool_calls: bool = True,
        on_result: Callback | None = None,
        on_duress: Callback | None = None,
    ) -> None:
        if timeout is not None and timeout <= 0:
            raise ValueError("timeout must be more than 0, or None.")
        self._owns_client = firewall is None
        self.firewall = firewall or AsyncFirewall(api_key, policy_name=policy_name)
        self.timeout = timeout
        self.session_id = session_id or str(uuid.uuid4())
        self.subject_id = subject_id
        self.blocked_message = blocked_message
        self.approval_message = approval_message
        self.verified_message = verified_message
        self.failed_challenge_message = failed_challenge_message
        self.check_output = check_output
        self.tool_server = tool_server
        self.fail_open = fail_open
        self.on_result = on_result
        self.on_duress = on_duress
        self._challenge_id: str | None = None
        self._pending_text: str | None = None
        self._tools_fingerprint: str | None = None
        self.tool_blocked_message = tool_blocked_message
        self.challenge_tool_calls = challenge_tool_calls
        #: Tool names the last TOOL_DEFINITIONS check said to withhold.
        self.withheld_tools: set[str] = set()
        self._checked_messages: set[str] = set()
        self._approved: list[str] = []
        #: The duress word answered a challenge in this session: from then on, a challenge is not asked
        #: and the tools in :attr:`_duress_tools` (the ones a duress challenge guarded) never run.
        self._duress = False
        self._duress_tools: set[str] = set()
        self._background: set[asyncio.Task[Any]] = set()
        self._tools_lock = asyncio.Lock()

    async def inspect(self, phase: str, **fields: Any) -> InspectResult:
        """Run one check. Errors and timeouts are logged and become BLOCK.

        With ``fail_open=True`` a check Autessa can't answer becomes ALLOW
        instead; a setup problem (a missing or rejected key, for example)
        stays BLOCK.
        """
        try:
            result = await asyncio.wait_for(
                self.firewall.inspect(self.session_id, phase, subject_id=self.subject_id, **fields),  # type: ignore[arg-type]
                timeout=self.timeout,
            )
        except asyncio.TimeoutError:
            logger.error("Autessa firewall check failed (%s): no answer within %g seconds", phase, self.timeout)
            result = self._fallback()
        except (AutessaError, ValueError) as err:
            if _setup_problem(err):
                logger.error(
                    "Autessa firewall check failed (%s): %s The check counts as blocked%s until this is fixed.",
                    phase,
                    err,
                    " even with fail_open=True" if self.fail_open else "",
                )
                result = self._fallback(setup_problem=True)
            else:
                logger.error("Autessa firewall check failed (%s): %s", phase, err)
                result = self._fallback()
        if self.on_result is not None:
            await _maybe_await(self.on_result(phase, result))
        if result.duress and self.on_duress is not None:
            await _maybe_await(self.on_duress(result))
        return result

    def _fallback(self, *, setup_problem: bool = False) -> InspectResult:
        allow = self.fail_open and not setup_problem
        return InspectResult(action="ALLOW" if allow else "BLOCK", enforced=True, reasons=["FIREWALL_ERROR"])

    async def _verify_answer(self, challenge_id: str, answer: str) -> tuple[str, Any]:
        """Send a challenge answer straight to verify. Returns ``(status, verify response)``.

        The answer goes only to the firewall, never to the model. A verify call
        that fails or times out counts as ``FAILED`` (with no response).
        """
        try:
            verdict = await asyncio.wait_for(
                self.firewall.challenge.verify(challenge_id, answer, transcript=answer), timeout=self.timeout
            )
        except asyncio.TimeoutError:
            logger.error("Autessa challenge check failed: no answer within %g seconds", self.timeout)
            return "FAILED", None
        except (AutessaError, ValueError) as err:
            logger.error("Autessa challenge check failed: %s", err)
            return "FAILED", None
        return verdict.status or "FAILED", verdict

    async def _note_duress(self, response: Any, tool_name: str | None = None) -> None:
        """The duress word answered a challenge: remember it for the rest of the session and tell ``on_duress``."""
        self._duress = True
        if tool_name:
            self._duress_tools.add(tool_name)
        if self.on_duress is not None:
            await _maybe_await(self.on_duress(response))

    async def _screen(self, text: str, *, early: bool = False) -> _Outcome:
        """Check one user message (or a challenge answer) and decide what happens.

        ``early`` is a spoken turn checked before it ends (LiveKit's preemptive
        generation): the check runs, but no challenge is started or answered,
        because the turn's final message still comes to ``on_user_turn_completed``.
        """
        if self._approved and text in self._approved:
            if not early:
                self._approved.remove(text)  # the request a passed challenge replays
            return _Outcome()
        if self._challenge_id and not early:
            status, response = await self._verify_answer(self._challenge_id, text)
            if status == "PENDING":
                return _Outcome(stop=True)
            self._challenge_id = None
            pending, self._pending_text = self._pending_text, None
            if status == "PASSED":
                say = [self.verified_message] if self.verified_message else []
                if response is not None and getattr(response, "duress", None):
                    # The duress word: it sounds like any pass, but the request it guarded isn't answered.
                    await self._note_duress(response)
                    return _Outcome(stop=True, say=[*say, DURESS_TOOL_RESULT])
                if pending:
                    self._approved.append(pending)
                return _Outcome(stop=True, say=say, replay=pending)
            return _Outcome(stop=True, say=[self.failed_challenge_message])
        result = await self.inspect("USER_INPUT", text=text)
        if result.needs_challenge and self._duress:
            # After the duress word nothing protected goes ahead, and nobody is asked again.
            return _Outcome(stop=True, say=[DURESS_TOOL_RESULT])
        if result.needs_challenge and result.challenge and result.challenge.challenge_id:
            if early:
                # Asked from on_user_turn_completed when the turn ends; a challenge started now would
                # take that final message (this same request) as its answer.
                return _Outcome(stop=True)
            self._challenge_id = result.challenge.challenge_id
            self._pending_text = _redacted(result) or text  # replayed once verified, masked when the server masked it
            return _Outcome(stop=True, say=[result.challenge.prompt or result.reply_or("Before I go on, I need to verify you.")])
        if result.blocked:
            return _Outcome(stop=True, say=[result.reply_or(self.blocked_message)])
        if result.needs_approval:
            return _Outcome(stop=True, say=[self.approval_message])
        if result.stops:
            # A challenge with no id can't be asked or verified, so the message is refused like a blocked one.
            return _Outcome(stop=True, say=[result.reply_or(self.blocked_message)])
        return _Outcome(redacted=_redacted(result))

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
        new_message.content = [REMOVED_PLACEHOLDER]  # stopped messages and answers never stay in the history
        session = agent.session
        for line in outcome.say:
            await _maybe_await(session.say(line))
        if outcome.replay:
            await _maybe_await(session.generate_reply(user_input=outcome.replay))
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
        if early and self._challenge_id:
            message.content = [REMOVED_PLACEHOLDER]
            return ""  # the challenge answer: verified when the turn ends, never given to the LLM
        outcome = await self._screen(text, early=early)
        if not outcome.stop:
            if outcome.redacted:
                message.content = [outcome.redacted]
            return None
        message.content = [REMOVED_PLACEHOLDER]  # stopped messages and answers never stay in the history
        if outcome.replay and agent is not None:
            replay = outcome.replay

            async def _replay() -> None:
                await _maybe_await(agent.session.generate_reply(user_input=replay))

            task = asyncio.ensure_future(_replay())
            self._background.add(task)  # keep a reference until it is done
            task.add_done_callback(self._background.discard)
        return " ".join(outcome.say)

    async def guard_llm_output(self, stream: AsyncIterable[Any] | Any) -> AsyncIterator[Any]:
        """Hold the LLM's reply until it ends, check it as FINAL_RESPONSE, then pass it on (or replace it).

        A blocked or challenged reply is never spoken: it is replaced with the
        policy's reply, else ``blocked_message``; a reply waiting for approval
        is replaced with ``approval_message``. When the firewall masked personal data in the reply (``redacted_text``),
        the masked text is spoken in place of the original (tool calls in the
        reply are kept).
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
        if result.needs_approval:
            yield self.approval_message
            return
        if result.stops:
            # Blocked or asking the person to verify: the reply is never spoken. A challenge can't be
            # answered here (the reply is already written), so a challenged reply is replaced like a blocked one.
            yield result.reply_or(self.blocked_message)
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
        firewall names (``withheld_tools`` or a blocking finding's
        ``tool_name``), all of them only when it stops and names none, and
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

        A stopped call raises ``ToolError`` (the model is told it was stopped)
        and the tool never runs. A call that needs the person to verify
        (CHALLENGE) waits while the agent asks them, the same way as for a
        message: their answer goes straight to the firewall, never to the
        model, and is removed from the history. If they pass, the tool runs;
        if not, ``ToolError`` with ``failed_challenge_message``, and the tool
        never runs. If they give the duress word, the tool doesn't run and the
        model gets only :data:`DURESS_TOOL_RESULT`; for the rest of the session
        that tool, and any call the firewall challenges, gets the same answer
        without running or asking. An enforced ``DURESS`` at the call doesn't
        run the tool, and at the result withholds it: the model gets only
        :data:`DURESS_TOOL_RESULT`. A stopped result is replaced with a short
        notice, so the model never sees it; a result in which the firewall
        masked personal data (``redacted_text``) is given to the model masked. A call to a tool in
        :attr:`withheld_tools` is refused the same way, without running it
        (it waits for a tool-definitions check still in flight). Other tools
        are returned as is.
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
                raise llm.ToolError(self.tool_blocked_message)
            call_args = _call_arguments(tool, args, kwargs, raw=raw)
            verdict = await self.inspect("TOOL_CALL", tool_name=name, args=_jsonable(call_args))
            if verdict.duress:
                # Enforced DURESS at the call: the tool doesn't run, and the model hears only that it isn't
                # available. Checked directly, not through ``stops``, which is False for DURESS in the
                # autessa-firewall versions this plugin supports.
                return DURESS_TOOL_RESULT
            if self._duress and (verdict.needs_challenge or name in self._duress_tools):
                # After the duress word, as in an Autessa agent: the tool it guarded never runs (even if the
                # firewall now allows it), and a challenge is not asked again. The model hears only this.
                return DURESS_TOOL_RESULT
            challenge = verdict.challenge if verdict.needs_challenge else None
            if challenge is not None and challenge.challenge_id and self.challenge_tool_calls:
                # Ask the person, as for a message; the tool waits for their answer.
                prompt = challenge.prompt or verdict.reply_or(DEFAULT_CHALLENGE_PROMPT)
                status, response = await self._challenge_at_tool_call(challenge.challenge_id, prompt)
                if response is not None and getattr(response, "duress", None):
                    # The duress word: the tool doesn't run, and the model hears only that it isn't available.
                    await self._note_duress(response, name)
                    return DURESS_TOOL_RESULT
                if status != "PASSED":
                    raise llm.ToolError(self.failed_challenge_message)
                # Passed: this verified call runs now, without a second TOOL_CALL check.
            elif verdict.stops:
                raise llm.ToolError(verdict.reply_or(self.tool_blocked_message))
            output = await _maybe_await(tool(*args, **kwargs))
            verdict = await self.inspect("TOOL_RESULT", tool_name=name, result=_jsonable(output))
            if verdict.duress:
                # Enforced DURESS at the result (it would disclose records in a duress conversation):
                # the result is withheld, and the model hears only that it isn't available.
                return DURESS_TOOL_RESULT
            if verdict.stops:
                return WITHHELD_RESULT
            return _redacted(verdict) or output

        wrapped = type(tool)(guarded, info)
        wrapped._autessa_guarded = True  # type: ignore[attr-defined]
        return wrapped

    async def _challenge_at_tool_call(self, challenge_id: str, prompt: str) -> tuple[str, Any]:
        """Ask the person to verify from inside a tool call. Returns ``(status, verify response)``.

        Runs a LiveKit ``AgentTask`` (``_ToolChallenge``), the way LiveKit
        collects input during a tool call. When it can't run (the tool was
        called outside a LiveKit session, or the session is closing), the
        challenge counts as failed and the tool doesn't run.
        """
        task = _ToolChallenge(self, challenge_id, prompt)
        try:
            await self._run_challenge_task(task)
        except (RuntimeError, llm.ToolError) as err:
            logger.error("Autessa firewall could not ask for verification at a tool call: %s", err)
            return "FAILED", None
        return task.status, task.response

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
    the answer is replaced with ``[message removed by the firewall]`` in the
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
        #: The verify response that completed the task (None if verify failed).
        self.response: Any = None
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
        status, response = await self._guard._verify_answer(self._challenge_id, text)
        if status == "PENDING" or self.done():
            return
        self.status, self.response = status, response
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
            firewall=AutessaFirewall(session_id=ctx.room.name),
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
