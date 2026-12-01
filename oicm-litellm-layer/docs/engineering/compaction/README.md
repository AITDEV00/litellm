# Context compaction research

Reference and research material for how coding-agent harnesses (Claude Code, OpenCode, Hermes, Pi, Codex, OpenClaw, OpenHands, Gemini CLI, Kimi Code) compact conversation context, and for the provider-side constraints that determine what survives a compaction. This is forward-looking research for a feature that is not implemented in the gateway yet.

## Pages

| Page | Trust label | Purpose |
|---|---|---|
| [Context compaction guide](context-compaction-guide.md) | Plan / research reference, evidence dated 2026-12-01 | Cross-harness architecture, per-provider request contracts, failure modes, measurement method, and the case for an external control plane over recursive summarization |

## Related material

- [Persona drift](../persona-drift/SPIKE.md) records the related finding that in-session compaction does not reliably reset the model's trained register
- [Three-system architecture](../architecture/THREE_SYSTEMS.md) and [routing and accounting contract](../architecture/DECISION_ROUTING_ACCOUNTING.md) define how requests are routed once they reach the gateway
