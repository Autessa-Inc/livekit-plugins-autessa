# Copyright 2026 Autessa, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Record a LiveKit Agents session and redact the full recording with Autessa SecurePass."""

from __future__ import annotations

import asyncio
import inspect
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

import numpy as np
from livekit import rtc

from autessa.core import AutessaError
from autessa.redact import AsyncChunkedUpload, AsyncRedact

from .log import logger

__all__ = ["AutessaRecorder", "RedactionResult", "USER_CHANNEL", "AGENT_CHANNEL"]

#: The user is channel 0; the agent is channel 1.
USER_CHANNEL = 0
AGENT_CHANNEL = 1


@dataclass
class RedactionResult:
    """The redacted session.

    Attributes:
        item_id: The SecurePass item id.
        status: ``COMPLETED``, ``QUEUED`` or ``ASSEMBLING`` (still running), ``FAILED`` or ``EXPIRED``.
        redacted_audio_url: A short-lived link to the redacted recording.
        transcript_url: A short-lived link to the redacted transcript JSON.
        spans: What was redacted: ``{"type", "startMs", "endMs", "channel"}``.
        transcript: The redacted transcript, when ``fetch_transcript=True``.
        error: Why it failed.
        item: The full SecurePass item.
    """

    item_id: str | None = None
    status: str = "FAILED"
    redacted_audio_url: str | None = None
    transcript_url: str | None = None
    spans: list[dict[str, Any]] = field(default_factory=list)
    transcript: Any = None
    error: str | None = None
    item: Any = None


ResultCallback = Callable[[RedactionResult], Awaitable[None] | None]


class _RecorderState:
    """What LiveKit's audio taps expect of a recorder."""

    def __init__(self) -> None:
        self.recording = False
        self._encoding = True

    def _end_run(self, *, channel: int) -> None:
        return None


class AutessaRecorder:
    """Records the user and the agent on two channels, then redacts the whole session.

    Nothing is redacted live and nothing in the session changes. Audio is
    uploaded in chunks every ``chunk_seconds`` while the session runs, placed
    at the time it was actually heard (agent audio that was cut off by an
    interruption is not recorded). When the session ends, :meth:`finish`
    finalizes the recording and SecurePass redacts the full audio.

    Example::

        recorder = AutessaRecorder(external_id=ctx.room.name, types=["CARD_NUMBER"])
        await session.start(agent=agent, room=ctx.room)
        recorder.attach(session)
        ctx.add_shutdown_callback(recorder.finish)

    Args:
        redact: An ``AsyncRedact``; otherwise one is made from ``api_key`` (or ``AUTESSA_API_KEY``).
        external_id: Your id for the session.
        language: ``en``, ``es`` or ``auto``.
        types: What to redact (default: your company's settings).
        redact_options: Any other redaction option, in snake_case, for example
            ``{"payment_segment": False}`` or ``{"keep": ["8005550100"]}``.
        sample_rate: The rate the recording is stored at (default 16000 Hz).
        chunk_seconds: Upload a chunk every this many seconds of audio (default 10).
        wait: In :meth:`finish`, wait for redaction to complete (default).
        fetch_transcript: Download the redacted transcript into the result.
        on_result: Called with the :class:`RedactionResult` (sync or async).
    """

    def __init__(
        self,
        *,
        redact: AsyncRedact | None = None,
        api_key: str | None = None,
        external_id: str | None = None,
        language: Literal["en", "es", "auto"] | None = None,
        types: Sequence[str] | None = None,
        redact_options: Mapping[str, Any] | None = None,
        sample_rate: int = 16000,
        chunk_seconds: float = 10.0,
        webhook_url: str | None = None,
        wait: bool = True,
        timeout: float = 900.0,
        fetch_transcript: bool = False,
        on_result: ResultCallback | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if chunk_seconds <= 0:
            raise ValueError("chunk_seconds must be more than 0.")
        self._owns_redact = redact is None
        self._redact = redact or AsyncRedact(api_key)
        self._create: dict[str, Any] = {
            **(redact_options or {}),
            "external_id": external_id,
            "language": language,
            "webhook_url": webhook_url,
            "types": list(types) if types is not None else None,
        }
        self.sample_rate = sample_rate
        self._chunk_bytes = min(int(sample_rate * 2 * chunk_seconds), 5 * 1024 * 1024)
        self._wait = wait
        self._timeout = timeout
        self._fetch_transcript = fetch_transcript
        self._on_result = on_result
        self._clock = clock
        self._state = _RecorderState()
        self._t0: float | None = None
        self._written = {USER_CHANNEL: 0, AGENT_CHANNEL: 0}  # samples per channel
        self._queue: asyncio.Queue[tuple[int, bytes] | None] = asyncio.Queue()
        self._worker: asyncio.Task[None] | None = None
        self._upload: AsyncChunkedUpload | None = None
        self._error: str | None = None
        self._finished: asyncio.Future[RedactionResult] | None = None
        self.result: RedactionResult | None = None

    # -- wiring ----------------------------------------------------------------

    def start(self) -> None:
        """Start recording (``attach`` calls this for you)."""
        if self._worker is None:
            self._t0 = self._clock()
            self._state.recording = True
            self._worker = asyncio.ensure_future(self._run_uploads())

    def attach(self, session: Any) -> None:
        """Tap a started ``AgentSession``'s audio input and output, and start recording.

        Call it after ``await session.start(...)``. Also finishes on the
        session's ``close`` event; for jobs, add ``ctx.add_shutdown_callback(recorder.finish)``
        too, so the upload completes before the process exits.
        """
        from livekit.agents.voice.recorder_io.recorder_io import RecorderAudioInput, RecorderAudioOutput

        if session.input.audio is not None:
            session.input.audio = RecorderAudioInput(
                recording_io=self._state, source=session.input.audio, on_frame=self.on_user_audio  # type: ignore[arg-type]
            )
        if session.output.audio is not None:
            session.output.audio = RecorderAudioOutput(
                recording_io=self._state, audio_output=session.output.audio, on_played=self.on_agent_audio  # type: ignore[arg-type]
            )
        session.on("close", lambda *_: asyncio.ensure_future(self.finish()))
        self.start()

    # -- capture ---------------------------------------------------------------

    def on_user_audio(self, started_at: float, frame: rtc.AudioFrame) -> None:
        """Add user audio that started at ``started_at`` (wall time)."""
        self._capture(USER_CHANNEL, started_at, frame)

    def on_agent_audio(self, started_at: float, frame: rtc.AudioFrame) -> None:
        """Add agent audio that played at ``started_at`` (wall time)."""
        self._capture(AGENT_CHANNEL, started_at, frame)

    def _mono16(self, frame: rtc.AudioFrame) -> bytes:
        """The frame as 16-bit mono PCM at ``sample_rate`` (first channel, linear resampling)."""
        samples = np.frombuffer(bytes(frame.data), dtype=np.int16)
        if frame.num_channels > 1:
            samples = samples[:: frame.num_channels]
        if frame.sample_rate != self.sample_rate and len(samples):
            n_out = max(1, round(len(samples) * self.sample_rate / frame.sample_rate))
            x_new = np.linspace(0, len(samples) - 1, n_out)
            samples = np.interp(x_new, np.arange(len(samples)), samples.astype(np.float32)).astype(np.int16)
        return samples.tobytes()

    def _capture(self, channel: int, started_at: float, frame: rtc.AudioFrame) -> None:
        if not self._state.recording or self._finished is not None:
            return
        if self._t0 is None:
            self._t0 = started_at
        pcm = self._mono16(frame)
        if not pcm:
            return
        position = max(0, round((started_at - self._t0) * self.sample_rate))
        written = self._written[channel]
        if position > written:
            self._put(channel, b"\x00\x00" * (position - written))  # silence for the gap
        # A start before the end of what is recorded is not repeated audio: LiveKit stamps user frames when they
        # arrive, so frames that arrive in a burst share a start time. Every frame is new audio; keep all of it.
        self._put(channel, pcm)

    def _put(self, channel: int, data: bytes) -> None:
        self._written[channel] += len(data) // 2
        self._queue.put_nowait((channel, data))

    async def _run_uploads(self) -> None:
        try:
            self._upload = await self._redact.chunked(
                "pcm16", self.sample_rate, channels=2, chunk_bytes=self._chunk_bytes, **self._create
            )
        except (AutessaError, ValueError) as err:
            self._error = f"Could not start the redaction item: {err}"
            logger.error(self._error)
        while True:
            item = await self._queue.get()
            if item is None:
                return
            if self._upload is None or self._error:
                continue
            try:
                await self._upload.write(item[1], item[0])
            except (AutessaError, ValueError) as err:
                self._error = f"Could not upload session audio: {err}"
                logger.error(self._error)
                self._close_upload()  # nothing more is sent, so don't keep the audio until the session ends

    # -- finish ----------------------------------------------------------------

    def _close_upload(self) -> None:
        """Delete the upload's temporary audio file, unless finishing already did."""
        close = getattr(self._upload, "close", None)  # older autessa-redact releases have no close()
        if close is not None:
            close()

    async def finish(self, *_: Any) -> RedactionResult:
        """Stop recording, finalize, and return the :class:`RedactionResult`. Safe to call more than once."""
        if self._finished is not None:
            return await asyncio.shield(self._finished)
        self._finished = asyncio.get_running_loop().create_future()
        self._state.recording = False
        try:
            if self._worker is not None:
                self._queue.put_nowait(None)
                await self._worker
            result = await self._finalize()
        except Exception as err:  # noqa: BLE001 - always resolve the result
            result = RedactionResult(item_id=self._upload.item_id if self._upload else None, error=str(err))
        finally:
            self._close_upload()
        self.result = result
        self._finished.set_result(result)
        if self._on_result is not None:
            out = self._on_result(result)
            if inspect.isawaitable(out):
                await out
        if self._owns_redact:
            await self._redact.aclose()
        return result

    async def _finalize(self) -> RedactionResult:
        if self._upload is None:
            return RedactionResult(error=self._error or "Recording never started.")
        item_id = self._upload.item_id
        if self._error:
            return RedactionResult(item_id=item_id, error=self._error)
        if not any(self._written.values()):
            return RedactionResult(item_id=item_id, error="No audio was recorded.")
        try:
            item = await self._upload.finish(wait=self._wait, timeout=self._timeout)
        except AutessaError as err:
            return RedactionResult(item_id=item_id, error=str(err))
        transcript = None
        if self._fetch_transcript and item.transcript_url:
            try:
                transcript = await self._redact.fetch_transcript(item)
            except AutessaError as err:
                logger.warning("Could not download the redacted transcript: %s", err)
        return RedactionResult(
            item_id=item.item_id or item_id,
            status=str(item.status or "QUEUED"),
            redacted_audio_url=item.redacted_audio_url,
            transcript_url=item.transcript_url,
            spans=[s.model_dump(by_alias=True, exclude_none=True) for s in (item.redactions or [])],
            transcript=transcript,
            error=item.error_message or item.error,
            item=item,
        )
