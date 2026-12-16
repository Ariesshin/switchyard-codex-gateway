# Changelog

## 2.0.0-rc.1 — release candidate

- Local Web setup for provider credentials, model lookup and manual entry, tier assignment, capabilities, priorities and client settings. Import and export portable settings without provider keys.
- Lite: native stage policy and two fixed tiers. Full adds local model-based routing and optional advisory collaboration. `switchyard-default` follows the selected mode.
- Preview, save, apply, verify, stop and roll back independently. The supervisor checks component readiness, protects occupied ports and attempts to restore the previous deployment on a failed switch.
- Separate opt-ins for advisor calls, transcript storage and cross-tier fallback. The request dashboard reports partial usage and reference costs without displaying prompts.
- Pinned native build, protocol fidelity fixes and no automatic redirects for provider requests. Optional managed decision installation requires separate non-commercial evaluation consent.
- **Migration:** use a [separate checkout](docs/upgrade.md). v2 runs in the foreground and does not import old account files, modify system login agents or manage an existing proxy. `switchyard` is the Full decision route. For the original rule-based mode choose `switchyard-policy`.
