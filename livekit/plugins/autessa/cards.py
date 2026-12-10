# Copyright 2026 Autessa, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Autessa Agent Cards as LiveKit function tools.

These wrap ``autessa.cards.card_tools``, so the LLM sees the same tools and the same answers as in every other
Autessa library. No answer ever holds a card number.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from livekit.agents import ToolError, function_tool
from livekit.agents.llm import RawFunctionTool

from autessa.cards import CARD_TOOL_NAMES, AgentCardIntent, AsyncAutessaCards, CardTool, card_tools
from autessa.core import AutessaError

from .log import logger

__all__ = ["AutessaCardTools", "CARD_TOOL_NAMES"]

#: What the LLM hears when Autessa can't be used at all (a key, permission or server problem). The details
#: go to the log, not to the user.
_UNAVAILABLE = "Payments aren't available right now. Tell the user you can't pay at the moment."


class AutessaCardTools:
    """Autessa Agent Cards as LiveKit function tools.

    The agent asks to pay; Autessa checks the request against the card's limits and your rules, and may
    ask a person to approve it by push notification. A card number never reaches the LLM. The request id
    comes last in each answer so the agent can check on it without reading it aloud.

    Example::

        cards = AutessaCardTools()
        agent = Agent(instructions="You order office supplies. Never read request ids aloud.", tools=cards.tools)

    Args:
        api_key: Your Autessa key (``AUTESSA_API_KEY`` when left out). It needs "Pay with Agent Cards".
        cards: An ``AsyncAutessaCards`` client to use instead.
        card_id: The card used when the LLM doesn't name one. Without it, the key's only card is used.
        only / exclude: Pick tools by name (see ``CARD_TOOL_NAMES``).
        check_wait_seconds: How long ``check_payment_request`` waits for the approver (default 20, so the
            user isn't left in silence for long).
        on_request: Called (sync or async) with each payment request (an ``AgentCardIntent``) a tool gets back.
    """

    def __init__(
        self,
        *,
        api_key: str | None = None,
        cards: AsyncAutessaCards | None = None,
        card_id: str | None = None,
        only: Sequence[str] | None = None,
        exclude: Sequence[str] | None = None,
        check_wait_seconds: float = 20,
        on_request: Callable[[AgentCardIntent], Any] | None = None,
    ) -> None:
        self._owns_client = cards is None
        self._cards = cards or AsyncAutessaCards(api_key)
        shared = card_tools(self._cards, card_id=card_id, check_wait_seconds=check_wait_seconds, only=only,
                            exclude=exclude, on_request=on_request)
        self._tools = [
            function_tool(
                _handler(t),
                raw_schema={"name": t.name, "description": t.description, "parameters": t.input_schema},
            )
            for t in shared
        ]

    @property
    def cards(self) -> AsyncAutessaCards:
        """The Agent Cards client the tools use."""
        return self._cards

    @property
    def tools(self) -> list[RawFunctionTool]:
        """The tools, for ``Agent(tools=...)`` or ``agent.update_tools(...)``."""
        return list(self._tools)

    async def aclose(self) -> None:
        """Close the client, if these tools made it."""
        if self._owns_client:
            await self._cards.aclose()


def _handler(tool: CardTool) -> Callable[[dict[str, object]], Awaitable[str]]:
    async def handler(raw_arguments: dict[str, object]) -> str:
        try:
            return await tool.arun(dict(raw_arguments or {}))
        except AutessaError as err:
            logger.warning("Autessa Agent Cards call failed: %s %s", err.code, err.message)
        # Raised outside the except block, so the Autessa error isn't chained onto what the LLM sees.
        raise ToolError(_UNAVAILABLE)

    return handler
