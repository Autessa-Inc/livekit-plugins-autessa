# Changelog

All notable changes to this package are listed here. This project uses semantic versioning.

## 0.1.1 (unreleased)

- `AutessaRecorder` takes `redact_options`, which passes any other redaction option, such as `payment_segment`, `keep` or `tuning`. Needs `autessa-redact` 0.1.1 or later.

## 0.1.0 (unreleased)

Initial release.

- `AutessaFirewall` and `AutessaFirewallAgent`: check user turns (spoken and typed), replies, tool definitions, tool calls and tool results; withhold only the tools the firewall names; challenges, approvals, duress events and the policy's `safe_reply`; monitor mode never stops or withholds.
- A tool call is checked with the arguments the tool runs with, by parameter name (defaults filled in, the `RunContext` left out, nested models as plain JSON), however LiveKit passes them; a raw-schema tool's arguments are sent as the model gave them. Before, arguments LiveKit passed positionally were left out, so a rule on a tool's arguments never matched.
- `fail_open=True` covers only an Autessa that can't answer (it can't be reached, times out, fails with a server error or a rate limit, or sends an answer that can't be read). A setup problem (no API key or one Autessa rejects, a key without the firewall permission, an account out of credit, a request Autessa refuses) is treated as blocked even then, and the log line gives the hint that says what to fix.
- A challenge on a tool call is asked by voice, as for a message: the call waits, the answer goes straight to verify (never to the model), and the tool runs only if it passes. `challenge_tool_calls=False` refuses such calls instead.
- A duress answer to a challenge sounds like any pass, but what it guarded doesn't happen: the tool doesn't run (the model gets "That isn't available right now."), or the message isn't answered (the agent says that instead). For the rest of the session later challenges aren't asked and that tool never runs, as in an Autessa agent.
- With LiveKit's preemptive generation, a spoken challenge answer is verified once, when the turn ends, and never reaches the LLM. An enforced DURESS at a tool call or tool result gives the model only "That isn't available right now.".
- A reply the firewall asks to verify (an enforced CHALLENGE at FINAL_RESPONSE) is never spoken: it is replaced with the policy's reply, else `blocked_message`, like a blocked reply. A user message challenged without a challenge id (so the challenge can't be asked or verified) is refused the same way. Before, both went through unchanged.
- `AutessaRecorder`: records the user and the agent, then redacts the full session with Autessa SecurePass (per-channel chunk counts; chunks reported missing are sent again once).
- `AutessaCallGrader`, `grade_transcript()` and `transcript_turns()`: grade finished calls with Autessa Evals.
- `AutessaCardTools`: Autessa Agent Cards as function tools (ask to buy, subscribe or pay a bill; check, cancel; cards, balance and vendors), with short results the agent can say. Never a card number.
- Needs LiveKit Agents 1.8.10 or later; tested with v1.8.10 and v1.8.13.
