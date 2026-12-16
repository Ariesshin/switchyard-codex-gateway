# Full: local decisions

Lite needs no decision model. Full uses a **local** service for tier and consultation decisions. The service can see request excerpts and embedded images; its answers can change the live route. Advisor filtering uses local rules. Use one of the following options.

## Bring your own service (including Linux and Intel Macs)

Install the base gateway with `./install.sh --lite`, then start a trusted, appropriately licensed **loopback** service yourself. In the Web console select **Full**, turn managed decisions **off**, set `deployment.decision_endpoint` to `http://127.0.0.1:8321` (or a free port in 1024–65535, distinct from the gateway and backend), save and apply. No StartLux install or consent flag is needed for an independent engine. The supervisor checks readiness but does not start or stop this service.

- `GET /health`: HTTP 200 and JSON `{"status":"ok"}` or `{"ready":true}`.
- `POST /v1/systemone`: accept the [StartLux dialect](https://github.com/StartLuxLabs/StartLux-Decision/blob/a99977d9332decc9fb27a2488b4a83b533b6cd5f/startlux_decide/server.py) of [System One](https://docs.typesafe.ai/api/system-one.md). The gateway sends `state`, named `questions` of type `choice` with `instructions` and `criteria`, `think_mode: "never"`, `none_check: false`, `return_details` and optionally `images` (embedded data URIs). No model field, credentials, redirects or cloud endpoint. Reject unsupported images rather than ignoring them.
- Return HTTP 200 `application/json` (≤64 KiB), e.g. `{"answers":{"tier":{"type":"choice","choice":"efficient","probabilities":{"efficient":0.98,"capable":0.02}}}}`. Echo the question ID and all options, finite probabilities summing to 1, and a highest-probability choice. For tier decisions the gateway compares `capable` against the configured threshold. Consultation uses the winning choice instead.

## Managed StartLux (optional, personal non-commercial evaluation only)

Requires Apple Silicon, macOS 14+, native arm64 `python3` 3.11+ with `venv`/`pip`, Bash and Git on `PATH`. Allow space for dependencies **plus** 5 GiB free for the model. The installer does not support Linux, Intel or Rosetta. Use the external option above or Lite instead.

**Read before opting in.** The [StartLux Labs v1.1 2B Instant MLX 4-bit model](https://huggingface.co/startlux-models/StartLux-Decision-v1.1-2B-Instant-MLX-4bit/tree/c713b05d1a5b0486899e96364ad61d8b10258b6a) is **[CC BY-NC 4.0](https://creativecommons.org/licenses/by-nc/4.0/)**, with attribution required. Retain its `LICENSE` and `NOTICE`; commercial use requires a separate license from StartLux Labs. [startlux-decide 1.1.0](https://github.com/StartLuxLabs/StartLux-Decision/tree/a99977d9332decc9fb27a2488b4a83b533b6cd5f) is Apache-2.0. The gateway's license does not relicense these components. No weights are bundled.

Only install if you accept these terms for **personal non-commercial evaluation**. From a fresh checkout use `./install.sh --full --personal-evaluation` to build the base gateway too. To add the service to an existing Lite installation:

```bash
bash bin/setup-decision-model.sh --personal-evaluation
bash bin/run-decision-model.sh --check
```

Setup uses `.runtime/startlux-venv`, [direct PyPI pins](../requirements-decision.txt) (pip resolves transitive dependencies), the pinned public Git commit and an anonymous Hugging Face download (~2.2 GB) under `.runtime/models/`. [The release lock](../decision-model.toml) fixes both revisions and SHA-256 digests. Only a verified download records `.runtime/startlux-personal-evaluation.json`, bound to the license and release. Missing or stale consent blocks launch; repeat setup only if you still agree. Keep `.runtime/` private and out of version control.

Setup does not start or reconfigure the gateway. In the console select **Full**, enable managed decisions, save and apply. The supervisor runs `bash bin/run-decision-model.sh [PORT]` in the foreground on `127.0.0.1` only (default `8321`). Do not also run a second copy. Launch rechecks the complete snapshot offline; `/health` reports `status: ok` and `model: startlux-2b-instant-local` after load. The local service has no authentication; use a trusted host. Defaults: one request in flight, 1–3 questions, 2,048 context tokens and up to two images. MLX buffer limits do not cap total process memory.

## Offline checks

`python3 -m decision_runtime --check` validates configuration only. The shell `--check` above additionally requires the native host, project venv, pinned engine origin and direct versions, consent, snapshot metadata hashes and weight size. Neither loads the model or proves readiness. `python3 -B scripts/test-decision-runtime.py` uses synthetic data and stubs, without packages, downloads or network listeners. It does not verify a real install, GPU inference, model quality or licensing eligibility.
