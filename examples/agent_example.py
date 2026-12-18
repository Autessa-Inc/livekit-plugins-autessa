# Copyright 2026 Autessa, Inc.
# SPDX-License-Identifier: Apache-2.0
"""A LiveKit voice agent guarded by the Autessa firewall, with the session redacted and graded afterwards.

The LLM is Claude. Speech uses Deepgram (speech to text) and Cartesia (text to speech);
swap in any LiveKit STT/TTS plugin you like.

An Autessa key has two parts, an id and a secret joined by a colon (`id:secret`); paste the whole thing.

    pip install livekit-plugins-autessa livekit-plugins-anthropic livekit-plugins-deepgram \
        livekit-plugins-cartesia livekit-plugins-silero
    export AUTESSA_API_KEY="<your Autessa key>"
    export ANTHROPIC_API_KEY="<your Anthropic key>"
    export DEEPGRAM_API_KEY="..." CARTESIA_API_KEY="..."
    export LIVEKIT_URL="wss://<your project>.livekit.cloud" LIVEKIT_API_KEY="..." LIVEKIT_API_SECRET="..."
    python agent_example.py dev
"""

from livekit.agents import AgentServer, AgentSession, JobContext, cli, function_tool
from livekit.plugins import anthropic, cartesia, deepgram, silero

from livekit.plugins.autessa import (
    AutessaCallGrader,
    AutessaFirewall,
    AutessaFirewallAgent,
    AutessaRecorder,
    RedactionResult,
)

server = AgentServer()


class OrderAgent(AutessaFirewallAgent):
    def __init__(self, firewall: AutessaFirewall) -> None:
        super().__init__(
            instructions="You help customers with their orders. Keep answers short.",
            firewall=firewall,
        )

    @function_tool
    async def lookup_order(self, order_id: str) -> str:
        """Look up an order's status by its id."""
        return f"Order {order_id} ships tomorrow."


def show(result: RedactionResult) -> None:
    print("Redaction:", result.status, result.redacted_audio_url)
    for span in result.spans:
        print(f"  {span['type']} from {span['startMs']} ms to {span['endMs']} ms")


def show_grade(result) -> None:
    rating = result.expected_outcome_verdict.rating if result.expected_outcome_verdict else None
    print("Grade:", "passed" if result.passed else "failed", rating)


@server.rtc_session()
async def entrypoint(ctx: JobContext) -> None:
    caller = await ctx.wait_for_participant()
    # One firewall session per call: the room's sid is unique, its name can be used again. The subject is the
    # identity your token server gave the caller, so verification and per-person checks follow the person.
    firewall = AutessaFirewall(session_id=await ctx.room.sid, subject_id=caller.identity)
    recorder = AutessaRecorder(
        external_id=ctx.room.name,
        types=["CARD_NUMBER", "CARD_CVV", "SSN"],
        on_result=show,
    )
    grader = AutessaCallGrader(
        external_id=ctx.room.name,
        expected_outcome="The customer gets their order status.",
        on_result=show_grade,
    )

    session = AgentSession(
        stt=deepgram.STT(),
        llm=anthropic.LLM(model="claude-opus-5-5"),
        tts=cartesia.TTS(),
        vad=silero.VAD.load(),
    )
    await session.start(agent=OrderAgent(firewall), room=ctx.room)
    recorder.attach(session)  # record both sides from now on
    ctx.add_shutdown_callback(recorder.finish)  # redact the full session when it ends
    grader.attach(session)  # collect the transcript from now on
    ctx.add_shutdown_callback(grader.finish)  # grade it when the call ends
    ctx.add_shutdown_callback(firewall.aclose)  # we made the firewall, so we close it

    await session.generate_reply(instructions="Greet the caller and ask how you can help.")


if __name__ == "__main__":
    cli.run_app(server)
