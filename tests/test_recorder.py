# Copyright 2026 Autessa, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Tests for AutessaRecorder: aligned two-channel capture, chunk upload, full-audio finalize."""

from __future__ import annotations

import json

import httpx
import respx
from livekit import rtc
from livekit.agents.voice import io

from autessa.redact import AsyncRedact
from livekit.plugins.autessa import AutessaRecorder

BASE = "https://api.test"
DONE = {
    "itemId": "itm_lk",
    "status": "COMPLETED",
    "redactedAudioUrl": "https://files.test/redacted.wav",
    "transcriptUrl": "https://files.test/t.json",
    "redactions": [{"type": "SSN", "startMs": 1000, "endMs": 2500, "channel": 0}],
}
T0 = 1_800_000_000.0


def frame(value: int, ms: int = 20, rate: int = 16000) -> rtc.AudioFrame:
    n = rate * ms // 1000
    return rtc.AudioFrame(data=bytes([value, 0]) * n, sample_rate=rate, num_channels=1, samples_per_channel=n)


def routes(router, uploaded):
    def chunk(req):
        uploaded[req.url.params["channel"]].extend(req.content)
        return httpx.Response(200, json={})

    return {
        "create": router.post(f"{BASE}/clients/call-redaction/items").mock(return_value=httpx.Response(200, json={"itemId": "itm_lk", "status": "RECEIVING"})),
        "chunk": router.put(url__regex=rf"{BASE}/clients/call-redaction/items/itm_lk/chunks/\d+").mock(side_effect=chunk),
        "finalize": router.post(f"{BASE}/clients/call-redaction/items/itm_lk/finalize").mock(return_value=httpx.Response(200, json={"status": "QUEUED"})),
        "get": router.get(f"{BASE}/clients/call-redaction/items/itm_lk").mock(return_value=httpx.Response(200, json=DONE)),
        "transcript": router.get("https://files.test/t.json").mock(return_value=httpx.Response(200, json={"text": "[SSN]"})),
    }


async def test_records_two_aligned_channels_and_finalizes():
    uploaded = {"0": bytearray(), "1": bytearray()}
    results = []
    with respx.mock(assert_all_called=False) as router:
        r = routes(router, uploaded)
        rec = AutessaRecorder(
            redact=AsyncRedact("kid:sec", base_url=BASE), external_id="room-1", types=["SSN"], chunk_seconds=0.02,
            redact_options={"payment_segment": False},
            fetch_transcript=True, on_result=results.append, clock=lambda: T0,
        )
        rec.start()
        rec.on_user_audio(T0, frame(1))
        rec.on_user_audio(T0 + 0.02, frame(1))
        rec.on_agent_audio(T0 + 0.10, frame(2, rate=24000))  # played 100 ms in, at 24 kHz
        rec.on_user_audio(T0 + 0.03, frame(1))  # overlaps what is already recorded: trimmed
        result = await rec.finish()
        again = await rec.finish()
    assert again is result and results == [result]
    assert json.loads(r["create"].calls.last.request.content) == {
        "format": "pcm16", "sampleRateHz": 16000, "channels": 2, "externalId": "room-1", "types": ["SSN"],
        "paymentSegment": False,
    }
    assert len(uploaded["0"]) == (320 + 320 + 160) * 2  # third frame trimmed to its new 10 ms
    lead = 1600 * 2  # 100 ms of silence before the agent spoke
    assert uploaded["1"][:lead] == b"\x00" * lead
    assert len(uploaded["1"]) > lead  # resampled agent audio follows
    assert r["finalize"].call_count == 1
    assert result.status == "COMPLETED" and result.spans == [{"type": "SSN", "startMs": 1000, "endMs": 2500, "channel": 0}]
    assert result.transcript == {"text": "[SSN]"}


async def test_nothing_recorded_and_upload_errors():
    uploaded = {"0": bytearray(), "1": bytearray()}
    with respx.mock(assert_all_called=False) as router:
        routes(router, uploaded)
        rec = AutessaRecorder(redact=AsyncRedact("kid:sec", base_url=BASE), clock=lambda: T0)
        rec.start()
        assert (await rec.finish()).error == "No audio was recorded."
    with respx.mock(assert_all_called=False) as router:
        r = routes(router, uploaded)
        r["chunk"].mock(return_value=httpx.Response(400, json={"errors": ["Bad chunk"]}))
        rec = AutessaRecorder(redact=AsyncRedact("kid:sec", base_url=BASE), chunk_seconds=0.01, clock=lambda: T0)
        rec.start()
        rec.on_user_audio(T0, frame(1))
        result = await rec.finish()
        assert result.status == "FAILED" and "Bad chunk" in result.error and r["finalize"].call_count == 0


async def test_missing_chunks_are_resent_once_then_named():
    uploaded = {"0": bytearray(), "1": bytearray()}
    with respx.mock(assert_all_called=False) as router:
        r = routes(router, uploaded)
        r["finalize"].mock(side_effect=[
            httpx.Response(422, json={"errorCode": "MISSING_CHUNKS", "missing": [{"channel": 0, "seq": 0}]}),
            httpx.Response(202, json={"status": "QUEUED"}),
        ])
        rec = AutessaRecorder(redact=AsyncRedact("kid:sec", base_url=BASE), chunk_seconds=0.02, clock=lambda: T0)
        rec.start()
        rec.on_user_audio(T0, frame(1))
        rec.on_agent_audio(T0, frame(2))
        result = await rec.finish()
        bodies = [json.loads(c.request.content) for c in r["finalize"].calls]
        resent = [c for c in r["chunk"].calls if c.request.url.params["channel"] == "0" and c.request.url.path.endswith("/chunks/0")]
    assert result.status == "COMPLETED" and len(bodies) == 2
    assert all(set(b["totalChunks"]) == {"0", "1"} for b in bodies)
    assert len(resent) == 2 and resent[0].request.content == resent[1].request.content
    with respx.mock(assert_all_called=False) as router:
        r = routes(router, uploaded)
        r["finalize"].mock(return_value=httpx.Response(422, json={"errorCode": "MISSING_CHUNKS", "missing": [{"channel": 1, "seq": 9}]}))
        rec = AutessaRecorder(redact=AsyncRedact("kid:sec", base_url=BASE), clock=lambda: T0)
        rec.start()
        rec.on_user_audio(T0, frame(1))
        result = await rec.finish()
    assert result.status == "FAILED" and "channel 1 seq 9" in result.error and r["finalize"].call_count == 2


class FakeInput(io.AudioInput):
    def __init__(self, frames):
        super().__init__(label="fake")
        self.frames = list(frames)

    async def __anext__(self):
        if not self.frames:
            raise StopAsyncIteration
        return self.frames.pop(0)


class FakeOutput(io.AudioOutput):
    def __init__(self):
        super().__init__(label="fake", capabilities=io.AudioOutputCapabilities(pause=False), sample_rate=16000)
        self.captured = []

    async def capture_frame(self, frame):
        await super().capture_frame(frame)
        self.captured.append(frame)

    def clear_buffer(self):
        pass

    def flush(self):
        super().flush()


class FakeIO:
    def __init__(self, audio):
        self.audio = audio


class FakeSession:
    def __init__(self):
        self.input = FakeIO(FakeInput([frame(5), frame(5)]))
        self.output = FakeIO(FakeOutput())
        self.handlers = {}

    def on(self, event, handler):
        self.handlers[event] = handler


async def test_attach_taps_session_audio_without_changing_it():
    uploaded = {"0": bytearray(), "1": bytearray()}
    with respx.mock(assert_all_called=False) as router:
        routes(router, uploaded)
        session = FakeSession()
        original_out = session.output.audio
        rec = AutessaRecorder(redact=AsyncRedact("kid:sec", base_url=BASE))
        rec.attach(session)
        got = [f async for f in session.input.audio]  # frames still reach the agent
        assert len(got) == 2 and bytes(got[0].data)[:2] == b"\x05\x00"
        await session.output.audio.capture_frame(frame(7))
        assert original_out.captured  # agent audio still reaches the room
        assert "close" in session.handlers
        result = await rec.finish()
    assert result.status == "COMPLETED"
    assert len(uploaded["0"]) >= 640  # both fake frames arrive at once, so they overlap in time
