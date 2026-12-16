# Native builds · 原生后端与规则引擎

在仓库根目录运行。两个构建入口互不依赖，支持任意顺序和重复运行；它们只编译、测试并安装本地二进制，不启动服务，也不需要模型或供应商密钥。

```bash
bash bin/build-fidelity-backend.sh  # .runtime/bin/switchyard-server-fidelity
bash bin/build-stage-policy.sh      # .runtime/bin/switchyard-stage-policy
python3 -B scripts/test-stage-policy.py
```

## 安装与离线使用

- 需要 Bash、Python 3.11+（仅标准库）、GNU 或 BSD `patch`、C 编译器和链接器，以及 **Rust/Cargo 1.96.1 或兼容的更新版本**。macOS 可安装 Xcode Command Line Tools；Debian/Ubuntu 可安装 `build-essential`、`patch` 和 `python3`。部分平台编译 `aws-lc-sys` 还需 CMake。
- 使用 [rustup](https://rustup.rs/) 时可执行 `rustup toolchain install 1.96.1 --profile minimal`，然后 `export RUSTUP_TOOLCHAIN=1.96.1`。也可将 `SWITCHYARD_RUST_BIN` 设为已安装的 `cargo` 和 `rustc` 所在目录。
- 首次构建需要连接 crates.io。默认使用标准 Cargo 缓存；若需项目内隔离，在**首次运行前**设置 `export CARGO_HOME="$PWD/.runtime/cargo-home"`，后续沿用同一目录。构建工作区、临时文件和共享 `target` 均位于 `.runtime/`，不改动 Cargo 缓存中的源文件。
- 在同一平台、工具链和缓存下成功构建过两个目标后，可以离线从源码重建，即使没有以前的 `.runtime/target`。缺少注册表索引或对应版本的 `.crate` 包时，请先联网完成构建。离线模式不会自动回退到联网。

```bash
CARGO_NET_OFFLINE=true bash bin/build-fidelity-backend.sh
CARGO_NET_OFFLINE=true bash bin/build-stage-policy.sh
```

## 调用约定

### 原生后端

`--config` 接收后端的 `schema_version = 1` TOML。`--dry-run` 只检查配置，不绑定端口，也不验证供应商是否可达。手动运行后端时请显式指定回环地址：上游默认监听所有网卡。

```bash
.runtime/bin/switchyard-server-fidelity --version
.runtime/bin/switchyard-server-fidelity --config "$CONFIG" --dry-run
.runtime/bin/switchyard-server-fidelity --config "$CONFIG" --host 127.0.0.1 --port "$PORT"
```

`CONFIG` 和 `PORT` 分别指向已生成的后端配置和可用本地端口。就绪检查 `GET /health` 返回 `200` 和 `{"status":"ok"}`。应用日常启动请使用网关的启动入口，不要把原生后端直接暴露为公网服务。

| `llm_clients.*.format` | `base_url` 示例 | 实际请求路径 |
| --- | --- | --- |
| `openai_chat` | `https://example.test/v1` | `/v1/chat/completions` |
| `openai_responses` | `https://example.test/v1` | `/v1/responses` |
| `anthropic_messages` | `https://example.test` 或 `https://example.test/v1` | `/v1/messages` |

OpenAI 格式不会自动添加 `/v1`。`api_key_env` 可省略；如设置，必须引用当前进程可读的非空环境变量，`--dry-run` 也会检查。请勿将密钥写入 TOML。`max_retries` 可取 0–10；由网关管理重试时可设为 0。同一客户端内若多个路由使用相同模型 ID，请共用一个 target，以免不同的 `extra_body` 互相覆盖。

### 本地规则引擎

命令参数依次为 HTTP 路径（`/v1/chat/completions`、`/v1/responses` 或 `/v1/messages`）和默认层（`efficient` 或 `capable`）。标准输入是一个对应协议的 JSON 请求体，最多 32 MiB；成功时标准输出仅有 `tier`、`source`、`confidence`、`image_count` 四个字段。参数错误、超限或解码失败以状态 2 退出，不回显输入。

```bash
python3 -B scripts/gen-routing-fixtures.py
.runtime/bin/switchyard-stage-policy /v1/chat/completions efficient < .runtime/fixtures/req_simple.json
# {"confidence":0.0,"image_count":0,"source":"fall_open","tier":"efficient"}
```

四份合成样例的 `model` 均为 `switchyard-policy`，分别覆盖 `fall_open`、`tests_passed`、`dimensions` 与 `override`。原生 `libsy` 使用最近 **3** 次工具活动，判定阈值 **0.5**。信号不足时直接使用指定默认层，不调用分类模型。图片只统计数量，不下载。Responses 工具结果应包含相同 `call_id` 的 `function_call`；上游会将未配对的结果当作普通用户文本。

## 上游、补丁与许可

来自 [NVIDIA-NeMo/Switchyard](https://github.com/NVIDIA-NeMo/Switchyard/tree/d0b9d50bc4cf5b3d1d74851be309b337df8ded84) 的五个 crates.io 包均为 **0.2.0**：
[server](https://crates.io/crates/switchyard-server/0.2.0)、[translation](https://crates.io/crates/switchyard-translation/0.2.0)、[libsy](https://crates.io/crates/switchyard-libsy/0.2.0)、[protocol](https://crates.io/crates/switchyard-protocol/0.2.0)、[llm-client](https://crates.io/crates/switchyard-llm-client/0.2.0)。

[构建助手](../native/build.py) 用 `cargo info` 获取缺失的 server、llm-client 和 translation 归档，按固定 SHA-256 校验，再于独立工作区解包。其余第三方依赖由 [Cargo.lock](../native/Cargo.lock) 固定并以 `--locked` 构建。[Cargo.toml](../native/Cargo.toml) 是供助手组装工作区的清单，不直接在 `native/` 中运行 Cargo。

[客户端补丁](../patches/switchyard-llm-client-0.2.0-no-redirects.patch) 禁止模型请求自动跟随 HTTP 重定向，避免将请求内容和自定义鉴权头带往其他服务。配置时请填写最终地址。

[本项目的翻译补丁](../patches/switchyard-translation-0.2.0-fidelity.patch) 处理 Responses 简式消息、文本与工具调用顺序、工具图片、流式参数去重和异常结束。两个二进制共用这份翻译实现。后端构建还会执行上游翻译测试和[跨协议回归测试](../scripts/fidelity-regression.rs)，通过后才替换已安装的文件。

Switchyard — Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. 上游使用 Apache License 2.0，原文见 [LICENSE](../native/LICENSE) 与 [NOTICE](../native/NOTICE)。本项目的额外修改已在补丁中标注。分发含上游代码的源码或二进制时请保留许可和归属声明，并遵守各第三方依赖的许可。此网关是独立项目。
