# Security and local data

## Operating boundary

This gateway is for one trusted user on a trusted host. The console, Python gateway and native backend bind to IPv4 loopback. The model APIs have no per-client authentication or quotas. Another local process can spend your upstream budget; a client key such as `local` is just a placeholder. Avoid shared machines, untrusted applications, port forwarding, reverse proxies and public listeners. A browser is not a security boundary for local services.

The console uses a random session credential. Auto-open exchanges a short-lived single-use fragment for access. The manual terminal link and local access code are credentials. Keep them private. The page removes the fragment and keeps access in the tab's session storage. A console restart invalidates old codes. State and configuration require a bearer credential. Write requests also require the exact local origin and a confirmation header. No third-party scripts or analytics are loaded.

## Where data goes

| Location | Contents |
| --- | --- |
| `.runtime/console/workspace.json` | Saved, previous and last applied configurations, **including plaintext keys**. Private directory 0700 and file 0600; this is not encryption. |
| `.runtime/console/access.token` | Current local console code, rotated on startup. |
| `.runtime/deployments/` | Generated settings with endpoints, identifiers and credential variable names. Provider keys are passed to the native subprocess environment, not embedded in the generated routes or command line. |
| `logs/decisions.jsonl` | Routing metadata, model IDs, timestamps, usage and errors. No prompt/response body by design. Limit retention yourself. |
| `.runtime/privacy/` | Local pseudonym mappings and key material. The store uses keyed digests rather than original identifiers. |
| `.runtime/synergy-advisor.json` | Local advisory accounting; estimates do not enforce a spending limit. |
| `.runtime/synergy-advisor-transcript.jsonl` and `.1` | Optional filtered advisor excerpts and replies. Off by default. Two files up to 32 MiB each. Disabling logging does not erase earlier records. |

Never check in, sync or share your runtime folder, logs, terminal output or browser session. Exported settings omit API keys but can still identify providers, projects and accounts. Review every imported destination before querying models, applying or running a test. The console cannot recognize arbitrary secrets pasted into public fields. Use the dedicated key input only. Removal from the current configuration does not revoke access or remove older copies from snapshots, filesystem backups or an already-running deployment. Revoke or rotate at the provider first.

The executor receives the actual request, including tool data and images where applicable. Full scoring can send excerpts and embedded images to your configured local decision service. The optional advisor receives a rule-filtered text excerpt, not permission to invoke tools. Rules may miss names, source code, business context and credentials; an advisor reply may also be sensitive. Disable advice, transcripts and cross-tier fallback if those disclosures are inappropriate. Failed filtering skips consultation. Cross-tier **execution** fallback can send an entire request to a different provider. Configure only trusted providers.

## Release process and reporting

Use a clean source checkout. Inspect `git diff --cached`, then run `bash scripts/check-no-secrets.sh` in a full Git clone. It checks the candidate files, index and reachable Git history. It is heuristic: always review destinations, examples, test data and commit metadata manually. Distribute a reviewed source archive rather than a copy of a working folder. Keep model weights separate under their own terms.

If a secret was shared, revoke it immediately. Report security issues privately through the repository's security reporting channel when available. Provide a minimal synthetic reproduction, version and platform. Do not attach keys, personal conversation content, raw logs or state files.
