# Copyright 2026 Autessa, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Tests for the Agent Cards function tools, with mocked HTTP (no network). All data is synthetic."""

from __future__ import annotations

import json
import time

import httpx
import pytest
import respx
from livekit.agents import Agent, ToolError
from livekit.agents.llm import is_raw_function_tool

from autessa.cards import AsyncAutessaCards
from livekit.plugins.autessa import CARD_TOOL_NAMES, AutessaCardTools

BASE = "https://api.test"
CARD = "0b6f3c1e-8a2d-4c57-9e10-2f4a6b8c0d11"
REQ = "7d3e5a10-2b4c-4e8f-9a61-0c5d2f7b8e94"
VENDOR = "5a9c1d2e-3f40-4b51-8c62-7d83e94f0a15"
NUMBER = "4242424242424242"


def _intent(status, **extra):
    body = {"id": REQ, "cardId": CARD, "type": "PURCHASE", "status": status, "merchantName": "Staples",
            "amountCents": 4250, "currency": "usd"}
    body.update(extra)
    return httpx.Response(200, json={"request": body})


def _tools(**kw):
    return AutessaCardTools(cards=AsyncAutessaCards("kid:sec", base_url=BASE), **kw)


async def _call(tools, name, args):
    tool = next(t for t in tools.tools if t.info.name == name)
    return await tool(args)


@pytest.fixture(autouse=True)
def no_real_waits(monkeypatch):
    now = [0.0]

    async def fake_sleep(seconds, *a, **k):
        now[0] += seconds

    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    monkeypatch.setattr("asyncio.sleep", fake_sleep)


def test_tools_and_schemas_work_in_an_agent():
    tools = _tools()
    assert [t.info.name for t in tools.tools] == list(CARD_TOOL_NAMES)
    assert all(is_raw_function_tool(t) for t in tools.tools)
    purchase = tools.tools[0].info.raw_schema
    assert purchase["parameters"]["required"] == ["merchant", "amountCents", "reason"]
    assert purchase["description"].startswith("Ask to buy something once.")
    agent = Agent(instructions="You order office supplies.", tools=tools.tools)
    assert {t.info.name for t in agent.tools} == set(CARD_TOOL_NAMES)
    assert [t.info.name for t in _tools(only=["pay_bill"]).tools] == ["pay_bill"]
    assert "pay_bill" not in [t.info.name for t in _tools(exclude=["pay_bill"]).tools]


@respx.mock
async def test_purchase_then_check():
    respx.post(f"{BASE}/clients/cards/cards").mock(return_value=httpx.Response(200, json={"cards": [{"id": CARD}]}))
    create = respx.post(f"{BASE}/clients/cards/intents").mock(return_value=_intent("PENDING_APPROVAL"))
    get = respx.post(f"{BASE}/clients/cards/intents/get").mock(return_value=_intent("PENDING_APPROVAL"))
    seen = []

    async def on_request(request):
        seen.append(request.status)

    tools = _tools(check_wait_seconds=5, on_request=on_request)
    said = await _call(tools, "request_purchase", {"merchant": "Staples", "amountCents": 4250, "reason": "Paper",
                                                   "items": [{"name": "Paper", "quantity": 5, "unitPriceCents": 850}]})
    assert said == (f"Waiting for a person to approve: purchase of $42.50 at Staples. A person was asked to approve it. "
                    f"Request {REQ}. Call check_payment_request with this request id to wait for the decision.")
    assert json.loads(create.calls.last.request.content)["items"] == [{"name": "Paper", "quantity": 5, "unitPriceCents": 850}]
    said = await _call(tools, "check_payment_request", {"requestId": REQ})
    assert said.endswith("It is still waiting: call check_payment_request again with the same request id.")
    assert json.loads(get.calls[0].request.content) == {"id": REQ, "waitSeconds": 5}
    get.mock(return_value=_intent("APPROVED", cardSummary=f"card ready {NUMBER}"))
    said = await _call(tools, "check_payment_request", {"requestId": REQ})
    assert said.startswith("Approved: purchase of $42.50 at Staples. card ready [card number removed].")
    assert NUMBER not in said
    assert seen[0] == "PENDING_APPROVAL" and seen[-1] == "APPROVED"


@respx.mock
async def test_other_tools():
    create = respx.post(f"{BASE}/clients/cards/intents").mock(return_value=_intent(
        "APPROVED", type="BILL_PAY", merchantName=None, vendorId=VENDOR, amountCents=48000, invoiceRef="INV-1"))
    respx.post(f"{BASE}/clients/cards/intents/cancel").mock(return_value=_intent("CANCELED"))
    respx.post(f"{BASE}/clients/cards/cards").mock(return_value=httpx.Response(200, json={"cards": [{"id": CARD, "name": "Ops"}]}))
    respx.post(f"{BASE}/clients/cards/balance").mock(return_value=httpx.Response(200, json={"spendableCents": 5000}))
    respx.post(f"{BASE}/clients/cards/vendors").mock(return_value=httpx.Response(200, json={"vendors": [
        {"id": VENDOR, "name": "Acme", "status": "ACTIVE", "firstPaidAt": "2026-10-01T00:00:00Z"}]}))
    respx.post(f"{BASE}/clients/cards/vendors/propose").mock(
        return_value=httpx.Response(200, json={"vendor": {"id": VENDOR, "name": "Acme", "status": "PENDING_DETAILS"}}))
    t = _tools(card_id=CARD)
    await _call(t, "request_subscription", {"merchant": "Figma", "amountPerCycleCents": 1500, "cadence": "MONTHLY", "reason": "Seat"})
    assert json.loads(create.calls.last.request.content)["cadence"] == "MONTHLY"
    assert await _call(t, "pay_bill", {"vendorId": VENDOR, "amountCents": 48000, "invoiceRef": "INV-1"}) == (
        f"Approved: bill payment of $480.00 for invoice INV-1. The payment was sent. Request {REQ}.")
    assert await _call(t, "cancel_payment_request", {"requestId": REQ}) == f"Canceled: purchase of $42.50 at Staples. Request {REQ}."
    assert await _call(t, "list_payment_cards", {}) == (
        f"Cards you may pay with:\n- Ops (id {CARD}): ACTIVE, a single-use card per purchase, bill pay off.")
    assert await _call(t, "card_balance", {}) == "Can pay up to $50.00 in one payment right now."
    assert await _call(t, "list_vendors", {}) == f"Vendors:\n- Acme (id {VENDOR}): ready to pay."
    assert (await _call(t, "propose_vendor", {"name": "Acme"})).startswith(f"Suggested Acme (id {VENDOR}).")


@respx.mock
async def test_refusals_are_text_and_outages_are_tool_errors():
    route = respx.post(f"{BASE}/clients/cards/intents").mock(
        return_value=httpx.Response(409, json={"errors": ["Agent Cards isn't turned on for this company."]}))
    t = _tools(card_id=CARD)
    args = {"merchant": "Staples", "amountCents": 100, "reason": "Pens"}
    assert await _call(t, "request_purchase", args) == (
        "Couldn't ask to make a purchase: Agent Cards isn't turned on for this company.")
    route.mock(return_value=httpx.Response(500, json={"errors": ["boom"]}))
    with pytest.raises(ToolError) as exc:
        await _call(t, "request_purchase", args)
    assert exc.value.message == "Payments aren't available right now. Tell the user you can't pay at the moment."
    assert exc.value.__context__ is None
