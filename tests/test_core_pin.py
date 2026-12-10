# Copyright 2026 Autessa, Inc.
# SPDX-License-Identifier: Apache-2.0
"""The pinned autessa-firewall core is one without the removed inspect ``overrides``."""

from __future__ import annotations

import inspect
import json

import httpx
import respx
from livekit.agents import function_tool

from autessa.core.models import FirewallInspectRequest, InspectRequest
from autessa.firewall import AsyncFirewall, Firewall
from livekit.plugins.autessa import AutessaFirewall


@function_tool
async def lookup_order(order_id: str) -> str:
    """Find an order by its id."""
    return "shipped"


def test_the_core_offers_no_overrides():
    for client in (Firewall, AsyncFirewall):
        assert "overrides" not in inspect.signature(client.inspect).parameters
    for model in (InspectRequest, FirewallInspectRequest):
        assert "overrides" not in model.model_fields


async def test_no_overrides_are_sent():
    bodies: list[dict] = []

    def answer(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"action": "ALLOW", "enforced": True})

    with respx.mock(assert_all_called=False) as router:
        router.post("https://aaf.test/clients/aaf/inspect").mock(side_effect=answer)
        client = AsyncFirewall("k:s", base_url="https://aaf.test")
        guard = AutessaFirewall(firewall=client, session_id="room-1")
        await guard.inspect("USER_INPUT", text="Where is my order?")
        await guard.guard_tool(lookup_order)(order_id="1042")
        await guard.check_tools([lookup_order])
        await client.aclose()
    assert [b["phase"] for b in bodies] == ["USER_INPUT", "TOOL_CALL", "TOOL_RESULT", "TOOL_DEFINITIONS"]
    assert all("overrides" not in b for b in bodies)
