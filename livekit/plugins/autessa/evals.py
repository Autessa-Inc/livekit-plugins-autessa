# Copyright 2026 Autessa, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Grade a finished LiveKit Agents call with Autessa Evals."""

from __future__ import annotations

import asyncio
import inspect
import json
from collections.abc import Awaitable, Callable, Iterable, Mapping
from typing import Any

from autessa.core.models import EvalGradeResponse
from autessa.evals import AsyncEvals, turn

from .log import logger

__all__ = ["AutessaCallGrader", "grade_transcript", "transcript_turns"]

GradeCallback = Callable[[EvalGradeResponse], Awaitable[None] | None]
ErrorCallback = Callable[[Exception], Awaitable[None] | None]

_ROLES = {"user": "USER", "assistant": "ASSISTANT"}


async def _maybe_await(value: Any) -> Any:
    return await value if inspect.isawaitable(value) else value


def _arguments(raw: Any) -> dict[str, str]:
    """Tool call arguments as a flat ``{name: text}`` map."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw) if raw.strip() else {}
        except ValueError:
            return {"arguments": raw}
    if not isinstance(raw, Mapping):
        return {} if raw is None else {"arguments": str(raw)}
    return {str(k): v if isinstance(v, str) else json.dumps(v, default=str) for k, v in raw.items()}


def _item_turn(item: Any, include_tools: bool) -> dict[str, Any] | None:
    if isinstance(item, Mapping):
        return dict(item) if item.get("role") else None
    kind = getattr(item, "type", None)
    if kind == "message":
        role = _ROLES.get(str(getattr(item, "role", "")))
        text = (getattr(item, "text_content", None) or "").strip()
        return turn(role, text) if role and text else None  # type: ignore[arg-type]
    if not include_tools:
        return None
    if kind == "function_call":
        return turn("TOOL_CALL", tool_name=item.name, arguments=_arguments(getattr(item, "arguments", None)))
    if kind == "function_call_output":
        return turn("TOOL_RESULT", tool_name=getattr(item, "name", None) or None, result=str(item.output))
    return None  # handoffs, config updates and other items are not part of the transcript


def _rename(t: dict[str, Any]) -> dict[str, Any]:
    if "tool_name" in t:
        t["toolName"] = t.pop("tool_name")
    return t


def transcript_turns(chat: Any, *, include_tools: bool = True) -> list[dict[str, Any]]:
    """Turn a LiveKit chat history into Evals turns.

    ``chat`` is a ``ChatContext`` (for example ``session.history``), a list of
    chat items, or a list of turns already made with ``autessa.evals.turn``.
    User and agent messages become USER and ASSISTANT turns; function calls and
    their outputs become TOOL_CALL and TOOL_RESULT turns (left out with
    ``include_tools=False``). System messages, handoffs and empty messages are skipped.
    """
    items: Iterable[Any] = getattr(chat, "items", chat) or []
    out = []
    for item in items:
        t = _item_turn(item, include_tools)
        if t is not None:
            out.append(_rename(t))
    return out


def _instructions_text(value: Any) -> str | None:
    if value is None:
        return None
    render = getattr(value, "render", None)
    text = render() if callable(render) else value
    return str(text) if text else None


async def grade_transcript(
    chat: Any,
    *,
    agent_instructions: str,
    expected_outcome: str | None = None,
    external_id: str | None = None,
    evaluation_notes: str | None = None,
    include_tools: bool = True,
    evals: AsyncEvals | None = None,
    api_key: str | None = None,
) -> EvalGradeResponse:
    """Grade one call's transcript and return the result.

    Example::

        result = await grade_transcript(
            session.history,
            agent_instructions="You help customers with their orders.",
            expected_outcome="The agent gives the order status.",
        )
        print(result.passed)

    Args:
        chat: A ``ChatContext``, a list of chat items, or a list of turns (see :func:`transcript_turns`).
        agent_instructions: What the agent was told to do.
        expected_outcome: Plain-English success criteria; when set, it decides pass or fail.
        external_id: Your id for the call.
        evaluation_notes: Extra grading guidance.
        include_tools: Send tool calls and results too (default True).
        evals: An ``AsyncEvals``; otherwise one is made from ``api_key`` (or ``AUTESSA_API_KEY``).
    """
    turns = transcript_turns(chat, include_tools=include_tools)
    if not turns:
        raise ValueError("The transcript has no turns to grade.")
    client = evals or AsyncEvals(api_key)
    try:
        return await client.grade(
            agent_instructions,
            turns,
            expected_outcome=expected_outcome,
            external_id=external_id,
            evaluation_notes=evaluation_notes,
        )
    finally:
        if evals is None:
            await client.aclose()


class AutessaCallGrader:
    """Collects a session's transcript and grades it with Autessa Evals when the call ends.

    Nothing in the session changes. User and agent messages (and tool calls and
    results) are collected as they are added to the conversation; when the
    session closes, the transcript is graded and ``on_result`` is called.

    Example::

        grader = AutessaCallGrader(expected_outcome="The agent gives the order status.", on_result=print)
        await session.start(agent=agent, room=ctx.room)
        grader.attach(session)
        ctx.add_shutdown_callback(grader.finish)

    Args:
        agent_instructions: What the agent was told to do. Defaults to the
            current agent's ``instructions`` when :meth:`attach` is called.
        expected_outcome: Plain-English success criteria; when set, it decides pass or fail.
        external_id: Your id for the call (for example ``ctx.room.name``).
        evaluation_notes: Extra grading guidance.
        include_tools: Send tool calls and results too (default True).
        evals: An ``AsyncEvals``; otherwise one is made from ``api_key`` (or ``AUTESSA_API_KEY``).
        on_result: Called with the ``EvalGradeResponse`` (sync or async).
        on_error: Called with the error when grading fails (sync or async). Errors are always logged.
    """

    def __init__(
        self,
        *,
        agent_instructions: str | None = None,
        expected_outcome: str | None = None,
        external_id: str | None = None,
        evaluation_notes: str | None = None,
        include_tools: bool = True,
        evals: AsyncEvals | None = None,
        api_key: str | None = None,
        on_result: GradeCallback | None = None,
        on_error: ErrorCallback | None = None,
    ) -> None:
        self._owns_evals = evals is None
        self._evals = evals or AsyncEvals(api_key)
        self.agent_instructions = agent_instructions
        self.expected_outcome = expected_outcome
        self.external_id = external_id
        self.evaluation_notes = evaluation_notes
        self.include_tools = include_tools
        self._on_result = on_result
        self._on_error = on_error
        self._items: dict[str, Any] = {}
        self._finished: asyncio.Future[EvalGradeResponse | None] | None = None
        self._close_task: asyncio.Future[EvalGradeResponse | None] | None = None
        #: The grade, once :meth:`finish` has run (None if grading failed or was skipped).
        self.result: EvalGradeResponse | None = None
        #: Why grading failed or was skipped.
        self.error: str | None = None

    # -- wiring ----------------------------------------------------------------

    def attach(self, session: Any) -> None:
        """Collect a started ``AgentSession``'s conversation, and grade it on the session's ``close`` event.

        Call it after ``await session.start(...)``. For jobs, add
        ``ctx.add_shutdown_callback(grader.finish)`` too, so grading completes
        before the process exits.
        """
        if self.agent_instructions is None:
            try:
                agent = session.current_agent
            except (AttributeError, RuntimeError):
                agent = None
            self.agent_instructions = _instructions_text(getattr(agent, "instructions", None))
        for item in getattr(getattr(session, "history", None), "items", None) or []:
            self.add_item(item)
        session.on("conversation_item_added", lambda ev: self.add_item(ev.item))
        session.on("function_tools_executed", self._on_tools)
        session.on("close", self._on_close)

    def _on_close(self, *_: Any) -> None:
        if self._close_task is None:
            self._close_task = asyncio.ensure_future(self.finish())  # kept so it isn't dropped

    def _on_tools(self, ev: Any) -> None:
        for call in getattr(ev, "function_calls", None) or []:
            self.add_item(call)
        for output in getattr(ev, "function_call_outputs", None) or []:
            self.add_item(output)

    def add_item(self, item: Any) -> None:
        """Add one chat item (each item is kept once, by id)."""
        if self._finished is not None or item is None:
            return
        key = getattr(item, "id", None) or f"_{len(self._items)}"
        self._items.setdefault(key, item)

    @property
    def turns(self) -> list[dict[str, Any]]:
        """The transcript collected so far, as Evals turns, in the order they happened."""
        ordered = sorted(enumerate(self._items.values()), key=lambda p: (getattr(p[1], "created_at", 0.0) or 0.0, p[0]))
        return transcript_turns([item for _, item in ordered], include_tools=self.include_tools)

    # -- finish ----------------------------------------------------------------

    async def finish(self, *_: Any) -> EvalGradeResponse | None:
        """Grade the transcript and return the result. Safe to call more than once.

        Returns None (and sets :attr:`error`) when there is nothing to grade or
        grading fails. It never raises for a failed grade: the error goes to
        ``on_error`` and the log. Every caller gets the same result, even when
        several call it at once.
        """
        if self._finished is not None:
            return await asyncio.shield(self._finished)
        finished: asyncio.Future[EvalGradeResponse | None] = asyncio.get_running_loop().create_future()
        self._finished = finished
        result: EvalGradeResponse | None = None
        failure: Exception | None = None
        try:
            try:
                turns = self.turns
                if not self.agent_instructions:
                    raise ValueError("No agent instructions to grade against; pass agent_instructions=.")
                if not any(t["role"] in ("USER", "ASSISTANT") for t in turns):
                    self.error = "Nothing was said, so there is nothing to grade."
                    logger.info(self.error)
                else:
                    result = await self._evals.grade(
                        self.agent_instructions,
                        turns,
                        expected_outcome=self.expected_outcome,
                        external_id=self.external_id,
                        evaluation_notes=self.evaluation_notes,
                    )
            except Exception as err:  # noqa: BLE001 - any failure is reported, never left hanging
                failure = err
                self.error = f"Could not grade the call: {err}"
                logger.error(self.error)
            finally:
                # Set even when cancelled, so other callers waiting on finish() never hang.
                self.result = result
                if not finished.done():
                    finished.set_result(result)
            if result is not None and self._on_result is not None:
                await self._call_back(self._on_result, result, "on_result")
            if failure is not None and self._on_error is not None:
                await self._call_back(self._on_error, failure, "on_error")
        finally:
            if self._owns_evals:
                self._owns_evals = False
                await self._evals.aclose()
        return result

    @staticmethod
    async def _call_back(callback: Callable[[Any], Any], value: Any, name: str) -> None:
        try:
            await _maybe_await(callback(value))
        except Exception:  # noqa: BLE001 - a failing callback must not break finish()
            logger.exception("AutessaCallGrader %s callback failed", name)
