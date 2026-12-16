# Switchyard Gateway v2

**English** · [简体中文](README.zh-CN.md) · [Web guide](docs/web.md) · [Upgrading](docs/upgrade.md) · [Security](SECURITY.md)

Configure model providers, group models and choose a routing mode in a local Web console. Clients can keep using one base URL and `switchyard-default` while you change the active mode in the browser. The console is in Simplified Chinese.

For a **trusted single-user machine**. The control plane is authenticated; the inference endpoints are loopback-only and do not authenticate local clients. Do not expose them to other users or the Internet.

## Start with Lite

From a fresh source checkout on macOS or Linux, use Bash and Python 3.11+. To run inference, install Rust/Cargo 1.96.1, a native compiler and linker, and `patch`. The first native build downloads pinned crates. See [build instructions](docs/native.md) for details and offline builds.

```bash
./install.sh --lite
./start.sh
```

The launcher opens the local console. Leave its terminal running. Use `--no-browser` for manual access or `--no-autostart` to skip automatic restoration. To explore the console before building, run `./install.sh --web-only` followed by `./start.sh --no-autostart`. You can save settings before the native components are installed.

Already running a gateway? Use **a separate checkout and three unused ports**. Do not overwrite an existing deployment. Example:

```bash
./start.sh --port 14010 --gateway-port 14000 --backend-port 14001 --no-autostart
```

## Configure in the browser

1. **供应商与模型** — choose a preset or custom endpoint. Provide the API base URL, protocol and key if required. The gateway supports OpenAI Chat Completions, OpenAI Responses and Anthropic Messages. For a local Codex proxy, run and sign in to your own compatible service separately.
2. **查询模型 / 手动添加模型** — query the provider's model directory or type an exact model ID. Assign candidates to the efficient or capable group. Lower priority numbers go first. Mark actual support for tools and images, especially for coding agents.
3. **模式与接入** — select a default mode. For automatic selection, provide eligible models in both groups. If you only use one group, select its fixed mode.
4. **预览更改 → 保存配置 → 应用并启动** — inspect changes, save locally, then start or switch the gateway. Applying can interrupt in-flight requests. The supervisor checks components, ports and the running version; a healthy process does not prove provider access.
5. **测试默认入口** — confirm a short live request. It may incur charges. Inspect **运行日志** to see which model actually ran. Then copy the base URL and model ID into your client.

For a starting layout, import [two-groups.json](examples/two-groups.json) under **导入与导出配置**. Its provider and model IDs are examples: replace them before use. Import creates a draft. Export excludes provider keys but includes service addresses and model names.

## Routing modes

| Model ID | Edition | Behavior |
| --- | --- | --- |
| `switchyard-policy` | Lite + Full | Native Switchyard 0.2.0 stage signals. Defaults to efficient; configurable default tier. No scoring model. |
| `switchyard-efficient` | Lite + Full | Only eligible efficient candidates, including retries. |
| `switchyard-capable` | Lite + Full | Only eligible capable candidates, including retries. |
| `switchyard` | Full | A local decision service scores the next step. The capable score is compared with the configured threshold. Decision failure favors capable. |
| `switchyard-synergy` | Full | Efficient executor. Chat requests may consult a capable text advisor after explicit enablement and local filtering. |

`switchyard-default` is an alias, not a sixth mode. Fixed groups never cross tiers. Automatic fallback and synergy fallback are separate, **off by default**. The latter can disclose the entire request to a capable executor even with advisor access off. Direct IDs under **直连与计价** address one candidate without alternate models.

### Optional Full edition

Use a compatible, trusted local System One service or install the optional StartLux runtime on Apple Silicon macOS 14+. Full is selected in **模式与接入** after the service is available. Installing Lite never downloads a decision model.

The optional StartLux weights are **CC BY-NC 4.0**. Read [the license and setup guide](docs/decision.md) before using `./install.sh --full --personal-evaluation` for eligible personal, non-commercial evaluation. No weights are included in this project.

## Client settings

| Setting | Default |
| --- | --- |
| Base URL | `http://127.0.0.1:4000/v1` |
| Model | `switchyard-default` |
| Client API key | `local` if a placeholder is required. Never use your provider key here. |

Use `GET /v1/models` or `GET /health` on the gateway. Generation accepts `POST /v1/chat/completions`, `/v1/responses`, or `/v1/messages`. Endpoint translation does not guarantee every provider-specific feature. The console (4010) and private backend (4001) are not client endpoints.

**路由策略 → 运行与恢复** lets you stop this gateway or restore the previous saved configuration. Rollback requires another apply. Closing a tab does not stop services. Ctrl+C stops the console and its children. A normal launch restores only the last applied version unless the gateway was explicitly stopped.

## Data and verification

Keys are plaintext in private local storage, including rollback and active snapshots. Keep `.runtime/` and `logs/` private. The selected provider receives the original request. Advisor filtering is best-effort and does not anonymize free text. Transcript storage is separate and off by default. Costs are partial estimates from [dated reference prices](reference-prices.json), not invoices. Read [the security notes](SECURITY.md) before enabling additional providers or sharing artifacts.

```bash
# After building Lite, run synthetic tests, including real loopback subprocesses.
python3 -B scripts/test-all.py
# In a complete, non-shallow Git checkout, scan files, index and reachable history.
bash scripts/check-no-secrets.sh
```

[Change log](CHANGELOG.md) · [Native dependencies and patches](docs/native.md) · [Optional decision service](docs/decision.md)

Independent project. Original gateway code is [MIT licensed](LICENSE). Switchyard components and derived patches retain [Apache-2.0](native/LICENSE) and [upstream notices](native/NOTICE). Other services, models and dependencies are subject to their own terms.
