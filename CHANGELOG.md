# Changelog

All notable changes to this package are listed here. This project uses semantic versioning.

## 0.2.1 (unreleased)

- `AutessaRecorder` keeps all the audio when frames arrive in bursts, as they can from a local microphone. Before, it kept the first frame of a burst, dropped the others and filled the gap with silence.
- When an upload fails during a session, `AutessaRecorder` deletes the temporary audio file right away. Needs `autessa-redact` later than 0.2.0; with 0.2.0 the file stays open until the recorder is gone.

## 0.2.0 (2026-12-16)

- The firewall plugin follows the server's instructions at every step. The texts come from the policy: the agent says its reply, and the model gets "This can't be done.", "Result removed by policy." or the note that a call is waiting for approval as the tool's result (not a `ToolError`). An action or instruction the plugin doesn't know stops the step.
- After a person passes a challenge, the same message or tool call is checked again, once, and only the new answer counts.
- A tool call that needs approval runs when the same call is made again after an admin approved it.
- Session ids are signed. `AutessaFirewall` takes `session_secret` and `session_environment`; without a secret the API key needs `AAF_SESSION_START`. An id the firewall can't use (a placeholder, or too short or long) raises when you make the `AutessaFirewall`. The examples use the room's `sid`, because a room name can be used again.
- Added `gated_tools`, `sensitive_tools` and `tool_types`, sent with each tool call and result. `tool_server` is sent with them too.
- A caller who hangs up while a message is checked no longer leaves an error in the log when the message is stopped.
- Added `AutessaFirewall.start_session()`. The agent calls it when it starts, so the first message doesn't wait for a session.
- `fail_open=True` applies only when Autessa can't be reached, is overloaded, fails or times out. An answer that isn't a verdict, and a refused session, always stop the step.
- Removed `on_duress` and everything that depended on it. For alerts, poll `events()` from a separate job with its own `AAF_MONITOR` key.
- Removed `approval_message`, `failed_challenge_message` and `tool_blocked_message`. `blocked_message` is used only when the server sends no reply.
- Needs `autessa-firewall`, `autessa-redact`, `autessa-evals` and `autessa-cards` 0.2.

## 0.1.1 (2026-12-17)

- `AutessaRecorder` takes `redact_options`, which passes any other redaction option, such as `payment_segment`, `keep` or `tuning`. Needs `autessa-redact` 0.1.1 or later.

## 0.1.0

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
