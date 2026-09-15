# Local LLM Gateway (CLIProxyAPI + Switchyard)

**English** · [简体中文](README.zh-CN.md)

Funnel every AI client on one Mac through a single entry point, and let the routing layer decide
per task between a cheap model and a strong one.

This deployment targets **macOS + Homebrew + cargo**: no Docker, no container orchestration, and no
network proxy in front of the upstreams. Persistence goes to the built-in **launchd**
(`bin/install-agents.sh`), and every dependency is a binary you already have on the machine.

> This repository contains **deployment scripts, configuration templates, and operations notes**.
> It ships no keys and does not redistribute any upstream binary.
> It is an **unofficial** third-party deployment, not affiliated with or endorsed by the companies
> mentioned below (see §10). The repository itself is MIT-licensed (see `LICENSE`); upstream
> components and their licenses are listed in §9.

**Requirements**

```bash
# 1) Gateway: wraps your subscription into an OpenAI-compatible endpoint (verified with 7.3.0)
brew install cliproxyapi

# 2) Routing server: pre-1.0; this deployment pins 0.2.0 (build with the Rust 1.96.1 toolchain)
cargo +1.96.1 install --locked switchyard-server --version 0.2.0
```

CLIProxyAPI is resolved from `PATH` (falling back to `/opt/homebrew/bin/cliproxyapi`); Switchyard
defaults to `$HOME/.cargo/bin/switchyard-server`. Set `CLIPROXYAPI_BIN` / `SWITCHYARD_BIN` to use other paths.

---

## 1. Architecture

```
  Any OpenAI / Anthropic compatible client · scripts / curl
                             │
        OpenAI-compatible /v1/chat/completions · /v1/responses
        Anthropic-compatible /v1/messages
                             │
                             ▼
              Switchyard  ── 127.0.0.1:4000
              stage_router + efficient_first
                             │
              ┌──────────────┴──────────────┐
              ▼                             ▼
     ┌──────────────────┐          ┌──────────────────┐
     │ efficient        │          │ capable          │
     │ deepseek-v4.1-   │          │ gpt-6-astra      │
     │ flash            │          │                  │
     │ via OpenCode Go  │          │ via CLIProxyAPI  │
     │ (direct HTTPS)   │          │                  │
     └────────┬─────────┘          └────────┬─────────┘
              │                             │
              ▼                             ▼
     opencode.ai/zen/go/v1      reasoning shim ── 127.0.0.1:8318
     (cheap subscription)                  │
                                          ▼
                              CLIProxyAPI ── 127.0.0.1:8317
                              drives the official codex client
                                          │
                                          ▼
                                Codex subscription (ChatGPT plan)
```

**What each tier is**

- **efficient**: cheap and fast, for simple work (case changes, one-line patches, formatting, quick questions).
- **capable**: the flagship model in the subscription, for complex work (cross-file refactors, architecture decisions, hard bugs).
- **Switchyard** reads `routes.toml` and uses the `stage_router` algorithm to decide between the two
  tiers from tool-result signals in the conversation. `picker = efficient_first` means it **prefers the
  cheap tier by default** and escalates to capable only when the signal is strong enough
  (`confidence_threshold = 0.5`).

**Ports**

| Service | Address | Notes |
|---|---|---|
| Switchyard | `127.0.0.1:4000` | clients connect here |
| reasoning shim | `127.0.0.1:8318` | Switchyard calls it; it forwards to CLIProxyAPI |
| CLIProxyAPI | `127.0.0.1:8317` | called by the shim only; clients never need it |

**The capable-side reasoning shim** (`bin/run-capable-shim.sh` + `scripts/capable-reasoning-shim.py`)
sits between Switchyard and CLIProxyAPI and does one thing: it fills an empty `reasoning_content` in a
response with a placeholder. Codex never emits that field, while the efficient tier's deepseek is a
thinking model that requires the assistant message holding the tool calls to carry `reasoning_content`
in any tool-continuation request — without it the upstream returns 400 (see §8). The shim gives the
client a value to store and send back; the `stage_router` logic is unaffected.

All three ports bind to loopback only. **Switchyard has no inbound authentication** (it is built for a
single local user), so never change it to `0.0.0.0`. For remote access, use Tailscale or a forwarded
port on your LAN.

---

## 2. Layout

```
<project root>/
├── LICENSE                   # MIT
├── README.md                 # English (this file)
├── README.zh-CN.md           # 简体中文
├── .env                      # the only place keys live, mode 600
├── .env.example              # committed template
├── routes.toml               # routing deployment file
├── cliproxyapi/
│   ├── config.yaml           # live configuration, mode 600
│   └── config.yaml.example   # committed template
├── bin/
│   ├── start.sh              # start the stack
│   ├── stop.sh               # stop the stack
│   ├── restart.sh            # restart the stack (or CLIProxyAPI alone)
│   ├── status.sh             # status + health checks + client settings
│   ├── config-hints.sh       # client connection cheatsheet (reused by start.sh / status.sh)
│   ├── logs.sh               # tail logs
│   ├── run-cliproxyapi.sh    # CLIProxyAPI launcher (reads keys from .env)
│   ├── run-switchyard.sh     # Switchyard launcher (reads keys from .env)
│   ├── run-capable-shim.sh   # reasoning shim launcher (see §1)
│   ├── install-agents.sh     # install the launchd agents (start at login, restart on crash)
│   └── uninstall-agents.sh   # remove the launchd agents
├── launchd/
│   ├── com.local.cliproxyapi.plist
│   ├── com.local.capable-shim.plist
│   └── com.local.switchyard.plist
├── scripts/
│   ├── init-secrets.sh           # generate .env / config.yaml, prompt for keys without echo
│   ├── check-no-secrets.sh       # prove no key reached any committed file
│   ├── capable-reasoning-shim.py # fill in the empty reasoning_content of capable responses (see §1)
│   └── gen-routing-fixtures.py   # build the four request bodies for tier-routing acceptance
└── logs/                         # runtime output (gitignored)
```

---

## 3. First-time setup (once)

```bash
cd /path/to/local-llm-gateway    # your own clone directory
./scripts/init-secrets.sh
```

The script is idempotent:

1. copies `.env.example` to `.env` when `.env` is missing;
2. generates a random local `CLIPROXY_API_KEY` (`sk-local-…`) when it is empty — **you never supply this one**;
3. prompts for `OPENCODE_GO_API_KEY` with **echo off** when it is empty;
4. renders that same `CLIPROXY_API_KEY` into `cliproxyapi/config.yaml`;
5. sets both files to `chmod 600`.

It reports "set / length" only and **never echoes a key value**.

### Codex subscription login (once)

CLIProxyAPI needs an OAuth credential to call the subscription on your behalf. **Use the device-code flow**:

```bash
cd /path/to/local-llm-gateway    # project root

tail -f /dev/null | cliproxyapi \
  -config "$PWD/cliproxyapi/config.yaml" \
  -codex-device-login
```

It prints a URL and a device code:

```
Codex device URL: https://auth.openai.com/codex/device
Codex device code: XXXX-XXXX
```

Open the URL in a browser, enter the code, and approve. The credential lands in
`~/.cli-proxy-api/codex-<hash>-<email>-plus.json`. **Tighten the permissions** (CLIProxyAPI writes them as 644):

```bash
chmod 700 ~/.cli-proxy-api && chmod 600 ~/.cli-proxy-api/*.json
```

This credential is a new, separate authorization, so your existing Codex CLI / ChatGPT.app login is
unaffected. Going the other way — copying `~/.codex/auth.json` over to share one credential — lets the
two refresh cycles log each other out.

> Log in with `-codex-device-login` (the command above). `-codex-login` needs an OAuth callback on
> `localhost:1455` and a long-lived process, so it fails in non-interactive environments (the browser
> reports "localhost refused to connect"); it also binds `*:1455` rather than `127.0.0.1`, so avoid it
> on untrusted networks during those few seconds.

---

## 4. Running

### Manual (for debugging)

```bash
./bin/start.sh        # start both services and wait for Switchyard
./bin/status.sh       # ports + launchd state + health checks + client settings
./bin/logs.sh         # tail logs
./bin/restart.sh      # restart both services
./bin/stop.sh         # stop both services
```

`./bin/restart.sh cpa` restarts CLIProxyAPI alone (use it when upstream connections time out, see §8);
`./bin/restart.sh sy` restarts Switchyard alone.

### launchd (recommended for daily use)

```bash
./bin/install-agents.sh     # install agents: start at login, restart on crash
./bin/status.sh
./bin/uninstall-agents.sh   # remove
```

Once the agents are installed, `./bin/start.sh` / `./bin/stop.sh` take the `launchctl` path
automatically. Without the agents, `start.sh` puts the services in the background with `nohup`, and
editor-integrated terminals reap detached processes when the command ends — use launchd above for
anything long-lived.

---

## 5. Client access

Any OpenAI / Anthropic compatible client that lets you set a Base URL can connect directly:

| Protocol | Endpoint |
|---|---|
| OpenAI-compatible | `http://127.0.0.1:4000/v1/chat/completions` · `http://127.0.0.1:4000/v1/responses` |
| Anthropic-compatible | `http://127.0.0.1:4000/v1/messages` |

**Inbound requests are not authenticated** (loopback only), but many clients insist on a key — any
non-empty value works. Use `switchyard` as the model name for automatic tiering, or
`switchyard-capable` / `switchyard-efficient` to force one tier.

### Scripts / curl

```bash
curl -sS http://127.0.0.1:4000/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"switchyard","messages":[{"role":"user","content":"hello"}]}'
```

`./bin/config-hints.sh` prints the same addresses and model names; `./bin/start.sh` and
`./bin/status.sh` repeat them when they finish, and the `brief` argument keeps only the copy-paste parts.

---

## 6. Verification

One-shot health check (it also prints the client settings; the `brief` argument prints only the
copy-paste parts):

```bash
./bin/status.sh
```

### 6.1 CLIProxyAPI direct (confirm the subscription channel)

```bash
KEY="$(grep -m1 '^CLIPROXY_API_KEY=' .env | cut -d= -f2-)"
curl -sS http://127.0.0.1:8317/v1/models -H "Authorization: Bearer $KEY"
```

Lists the models available in the subscription. This machine returns 12:

```
gpt-6-astra   gpt-5.6-sol    gpt-5.6-luna   gpt-5.6-terra
gpt-5.5       gpt-5.3-codex-spark          codex-auto-review
gpt-image-1.5 gpt-image-2    gpt-image-2.5  gpt-image-2.5-flare  gpt-image-2.5-sunburst
```

An unauthenticated request must return `401` (proof that the key is enforced).

Check the efficient side directly as well (`deepseek-v4.1-flash` is confirmed to be in the OpenCode Go list):

```bash
set -a; . ./.env; set +a
curl -sS https://opencode.ai/zen/go/v1/models \
  -H "Authorization: Bearer $OPENCODE_GO_API_KEY" | python3 -m json.tool | head -n 40
```

`targets.efficient.id` in `routes.toml` must match one entry in that list **character for character**,
or you get `Invalid API key` or `model not found`.

### 6.2 Switchyard tiered routing

Tiering keys off **tool execution signals**, so a request with no tool result falls back to the default
tier, and a one-line natural-language prompt will not show escalation. It looks at the **last 3 tool
results** only, per `recent_turn_window = 3`.

Build four reproducible request bodies:

```bash
./scripts/gen-routing-fixtures.py          # writes /tmp/req_{simple,settled,complex_a,complex_b}.json
```

Send them in turn and watch `served_model`:

```bash
for T in simple settled complex_a complex_b; do
  printf '%-11s ' "$T"
  curl -sS http://127.0.0.1:4000/v1/chat/completions \
    -H 'Content-Type: application/json' --data-binary "@/tmp/req_$T.json" \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["model"])'
done
```

Expected results:

| Case | Scenario | Expected served_model |
|---|---|---|
| `simple` | single prompt, no tool activity | `deepseek-v4.1-flash` (efficient) |
| `settled` | code just changed, tests pass, no errors | `deepseek-v4.1-flash` (efficient) |
| `complex_a` | failing tests + read-only deep turn | `gpt-6-astra` (capable) |
| `complex_b` | build killed by OOM | `gpt-6-astra` (capable) |

### 6.3 Reading the tier decisions

```bash
curl -sS http://127.0.0.1:4000/v1/stats; echo
tail -n 5 logs/routing.jsonl
curl -sS http://127.0.0.1:4000/metrics | grep switchyard_requests_total
```

`/v1/stats` has two sections:

- `models`: counts by **model actually served** — both models appear here.
- `tiers`: counts by **tier**, `strong` / `weak`.

Each line of `logs/routing.jsonl` is one record; the fields that matter are `model` and `tier`:

```
ts=...  model=deepseek-v4.1-flash  tier=''        prompt=  40 completion=  51   # simple: fell through to the default tier
ts=...  model=deepseek-v4.1-flash  tier='weak'    prompt= 222 completion=  64   # settled: explicit de-escalation
ts=...  model=gpt-6-astra          tier='strong'  prompt= 771 completion=1214   # complex_a: explicit escalation
ts=...  model=gpt-6-astra          tier='strong'  prompt= 439 completion= 971   # complex_b: hard escalation
```

**An empty `tier` means the router abstained.** No signal formed a decision that turn, so it
**fell open** to the tier named by `picker`. So:

- `tier="strong"` / `"weak"` = the tier a signal or a hard rule picked explicitly;
- `tier=""` = abstained and fell to the default tier (`efficient_first` here, so efficient);
- the `tiers` section of `/v1/stats` **counts only the first two**; abstentions appear in `models`
  only. To reconcile the totals, compare the sum of `models[*].calls` against `total_requests`.

### 6.4 Config validation (binds no port)

```bash
set -a; . ./.env; set +a
"$HOME/.cargo/bin/switchyard-server" --config routes.toml --dry-run
# expected: server OK: switchyard, switchyard-capable, switchyard-efficient
```

### 6.5 Proving no key was committed

```bash
./scripts/check-no-secrets.sh
```

Covers the publish set (including untracked files) and the full Git history: key patterns, leaks of
real `.env` values, whether sensitive files were ever committed, sensitive paths, home-directory
paths, and email addresses. It prints file names and counts only — **never the matched content** —
and exits 0 on success.

---

## 7. Routing rules

The `stage_router` score (from `src/algorithms/util/stage.rs` in `switchyard-libsy 0.2.0`):

```
raw  = 0.10 × (severity/0.7 + spinning + exploring − production_intensity)
conf = |tanh(5 × raw)|
```

All four dimensions come from **tool calls and tool results**, and all of them look at the last
`recent_turn_window` entries (3 right now):

| Dimension | Value |
|---|---|
| `severity` | highest severity matched by the last 3 tool results against the error table: `0.3` non-zero exit / `0.7` hard error / `1.0` critical |
| `spinning` | `turn_depth ≥ 8` and the window neither produces nor investigates (idling) |
| `exploring` | `turn_depth ≥ 8` and the window only reads or plans, without writing |
| `production_intensity` | share of `(write + edit)` among all tool operations in the window |

Decisions run in order, **first match wins**:

1. **Hard escalation** → capable: `severity ≥ 1.0` (OOM, connection refused, …) or a context-compaction marker.
2. **Hard de-escalation** → efficient: tests pass **and** code was just written or edited **and** the window has no errors.
3. **Score**: take the sign of `raw` only when `conf ≥ confidence_threshold` (`0.5` right now).
4. **Fall through**: otherwise the router abstains and drops to the tier named by `picker` (`efficient_first` → efficient).

Keyword tables (from the source): the OOM class is `out of memory` / `memoryerror` /
`cannot allocate memory`; the connection class is `connection refused` / `econnrefused`; the hard-error
class includes `traceback (most recent call last)`, `assertionerror`, `valueerror:`, `syntaxerror:`,
`modulenotfounderror:`, `filenotfounderror:`, `no such file or directory`, `timed out`; the non-zero
exit class is `exit code 1` / `returned non-zero`. Tool names decide read versus write:
`${Read, View, read_file, search_files}` count as reads, `${Write, create_file, write_file}` as writes,
`${Edit, MultiEdit, str_replace, patch}` as edits, and `Bash`-style tools are classified from the
command text (`cat >`, `sed -i`, … count as writes/edits).

**Tuning notes:**

- **A single hard error is not enough to escalate.** On its own, `severity = 0.7` gives
  `conf = tanh(0.5) = 0.462 < 0.5`, just under the threshold. You need two axes corroborating each
  other (an error **plus** a deep read-only turn), or a hard-escalation match.
- **Errors outside the window do not affect the score.** `severity` looks at the last 3 tool results
  only, so a stack trace from the 4th turn back has no effect on routing.
- **With `turn_depth < 8`, `spinning` and `exploring` are always 0**, leaving `severity` as the only
  axis in short sessions, where the decision usually stops at step 3 or 4. To let short sessions
  escalate, either lower `confidence_threshold` or give `routes.switchyard` the optional
  `llm_fallback` (a judge).

Rule of thumb for `confidence_threshold`: `~0.3` escalates on one signal, `~0.5` needs one and a half,
`~0.7` needs two that corroborate each other.

To see the abstention reason and the per-request score, raise the log level and send the request again:

```bash
RUST_LOG=switchyard_server=debug,libsy=debug ./bin/run-switchyard.sh
```

---

## 8. Troubleshooting

**The efficient tier returns `The reasoning_content in the thinking mode must be passed back to the API`.**
deepseek is a thinking model: in any request that ends with a tool result, the assistant message that
issued the tool calls must carry `reasoning_content`. Codex, the capable tier, never emits that field,
so the combination "a capable turn immediately followed by an efficient tool continuation" hits it.
The shim in §1 exists for exactly this: check that 8318 is listening in `./bin/status.sh`, and if it is
not, run `./bin/restart.sh shim` or reinstall the agents.

**Upstream connection timeouts.** The logs show
`utls: dial upstream: dial tcp <IP>:443: connect: operation timed out` with the address landing in a
network range unrelated to `chatgpt.com`, while `dig` returns a normal address: the process cached a
stale resolution. `./bin/restart.sh cpa` brings it back.

**`cliproxyapi/logs/error-*.log` dumps whole request bodies.** When a request fails, CLIProxyAPI writes
the `Authorization` header and the complete request body (system prompt, conversation) to disk; a single
file can reach hundreds of KB. They are gitignored; treat them as your conversation records and delete
them once you are done debugging.

---

## 9. Third-party components and licenses

This repository is **deployment scripts + configuration templates + operations notes**. It contains no
upstream source code and redistributes no upstream binaries; install every upstream from its official
channel (see "Requirements" above). Each is licensed independently — comply with each:

| Component | Role here | License and source |
|---|---|---|
| CLIProxyAPI | wraps Codex and other subscriptions into a local OpenAI-compatible endpoint (`127.0.0.1:8317`) | MIT · Copyright (c) Luis Pater / Router-For.ME · <https://github.com/router-for-me/CLIProxyAPI> |
| Switchyard (`switchyard-server`, `switchyard-libsy`) | tiered routing server and the `stage_router` algorithm library (`127.0.0.1:4000`) | Apache-2.0 · NVIDIA Corporation · <https://github.com/NVIDIA-NeMo/Switchyard> |
| Codex / ChatGPT subscription | upstream model source for the capable tier | OpenAI terms of service |
| OpenCode Go | upstream model source for the efficient tier | that service's own terms |

This repository itself is released under the **MIT** license; see `LICENSE` for the full text.

The `stage_router` formula and keyword tables in §7 are excerpts from the `switchyard-libsy 0.2.0`
source (Apache-2.0, full text in the upstream repository) and serve to explain behavior; treat the
upstream source as authoritative.

---

## 10. Disclaimer and scope

- **Unofficial**: this project is not affiliated with, sponsored by, or endorsed by OpenAI, NVIDIA,
  OpenCode, Anthropic, or their products; product names appear for identification only, and trademarks
  belong to their respective owners.
- **Upstream terms are your responsibility**: turning subscription credentials (a ChatGPT plan, OpenCode
  Go, …) into a general-purpose API endpoint for other clients may conflict with those services' terms.
  Confirm your account's terms allow it before deploying this way; the author is not responsible for
  account risk controls or bans.
- **Single local user only**: the gateway has **no inbound authentication** and all three ports bind
  `127.0.0.1` (see §1). Do not change them to `0.0.0.0`, and do not deploy on shared machines or on
  networks other people can reach.
- **Credentials are your responsibility**: the high-value files that belong to you are `.env`,
  `cliproxyapi/config.yaml`, and `~/.cli-proxy-api/*.json` — do not commit them, share them, or put them
  in public backups; if you suspect a leak, reissue the credential upstream.
- **Publish with git, not by zipping the directory**: `.env`, `cliproxyapi/config.yaml`, and `logs/`
  (including the request dumps in `cliproxyapi/logs/`) sit right there in the working directory, so
  zipping the folder and sending it to someone leaks credentials and conversation records. Share and
  back up with `git push` only, and run `./scripts/check-no-secrets.sh` (it scans Git history too)
  before publishing.
- **Network requirement**: the capable tier needs a stable direct connection to `chatgpt.com` (see §8
  for handling connection timeouts).
- **No warranty**: provided "as is" under the MIT terms; the author accepts no liability for any loss
  arising from use or misuse.
