# 本地 LLM 网关（CLIProxyAPI + Switchyard）

把一台 Mac 上所有 AI 客户端收敛到一个入口，由路由层按任务在「便宜模型」和「强模型」之间自动决策。

这套部署面向 **macOS + Homebrew + cargo**：不用 Docker、不用容器编排，也不需要给上游配置网络代理，
常驻交给系统自带的 **launchd**（`bin/install-agents.sh`），依赖全是本机已有的二进制。

> 仓库只含**部署脚本、配置模板和运维笔记**，不含任何密钥，也不重新分发上游二进制。
> 本项目是**非官方**的第三方部署方案，与文中提到的各家公司没有隶属或背书关系（见 §10）。
> 本项目自身用 MIT 许可（见 `LICENSE`）；依赖的上游组件与各自的许可见 §9。

**环境要求**

```bash
# 1) 网关：把订阅封装成 OpenAI 兼容端点（本项目验证过 7.3.0）
brew install cliproxyapi

# 2) 路由服务器：pre-1.0，本部署锁定 0.2.0（建议用 Rust 1.96.1 工具链编译）
cargo +1.96.1 install --locked switchyard-server --version 0.2.0
```

两个可执行文件默认从 `PATH` 找；要指定别的路径就设 `CLIPROXYAPI_BIN` / `SWITCHYARD_BIN`。

---

## 1. 架构

```
  Cursor        Claude Code        Codex CLI        脚本 / curl
     │               │                │                 │
     └───────────────┴────────────────┴─────────────────┘
                             │
        OpenAI 兼容 /v1/chat/completions · /v1/responses
        Anthropic 兼容 /v1/messages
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
     │ 走 OpenCode Go   │          │ 走 CLIProxyAPI   │
     │ （直连 HTTPS）    │          │                  │
     └────────┬─────────┘          └────────┬─────────┘
              │                             │
              ▼                             ▼
     opencode.ai/zen/go/v1      CLIProxyAPI ── 127.0.0.1:8317
     （便宜订阅，按量计费）      内部驱动官方 codex 客户端
                                         │
                                         ▼
                              Codex 订阅（ChatGPT 计划）
```

**两个层各自是什么**

- **efficient**：便宜、快，用于简单任务（改大小写、补一行、格式化、简单问答）。
- **capable**：订阅里的旗舰模型，用于复杂任务（跨文件重构、架构决策、难 bug）。
- **Switchyard** 读取 `routes.toml`，用 `stage_router` 算法根据对话里的 tool-result 信号在两层间决策，
  `picker = efficient_first` 表示**默认偏向便宜层**，只有信号足够强（`confidence_threshold = 0.5`）才升级到 capable。

**端口**

| 服务 | 地址 | 说明 |
|---|---|---|
| Switchyard | `127.0.0.1:4000` | 客户端连这个 |
| CLIProxyAPI | `127.0.0.1:8317` | 只被 Switchyard 调用，客户端不需要直连 |

两个端口都只绑回环。**Switchyard 自身没有入站鉴权**（这是它刻意只为本地单用户设计的），
所以绝对不要把它改成 `0.0.0.0`。要远端访问就走 Tailscale / 内网端口转发。

---

## 2. 目录

```
<项目根目录>/
├── LICENSE                   # MIT
├── .env                      # 唯一的密钥存放处，权限 600，永不入库
├── .env.example              # 入库的模板（只有变量名）
├── routes.toml               # 路由部署文件：只有 api_key_env 变量名，不含密钥
├── cliproxyapi/
│   ├── config.yaml           # 实际运行配置，权限 600，永不入库
│   └── config.yaml.example   # 入库的模板
├── bin/
│   ├── start.sh              # 启动服务栈
│   ├── stop.sh               # 停止服务栈
│   ├── restart.sh            # 重启服务栈（含单独重启 CLIProxyAPI）
│   ├── status.sh             # 状态 + 健康检查 + 客户端配置
│   ├── config-hints.sh       # 客户端接入配置速查（start.sh / status.sh 复用）
│   ├── logs.sh               # 看日志
│   ├── run-cliproxyapi.sh    # CLIProxyAPI 启动包装（从 .env 读密钥）
│   ├── run-switchyard.sh     # Switchyard 启动包装（从 .env 读密钥）
│   ├── install-agents.sh     # 安装 launchd 代理（开机自启、崩溃自拉）
│   └── uninstall-agents.sh   # 卸载 launchd 代理
├── launchd/
│   ├── com.local.cliproxyapi.plist
│   └── com.local.switchyard.plist
├── scripts/
│   ├── init-secrets.sh           # 生成 .env / config.yaml，隐藏提示索取密钥
│   ├── check-no-secrets.sh       # 证明密钥不在任何入库文件里
│   └── gen-routing-fixtures.py   # 生成分层路由验收用的四个请求体
└── logs/                         # 运行产物（已 gitignore）
```

---

## 3. 首次配置（只需一次）

```bash
cd /path/to/local-llm-gateway    # 换成你自己的克隆目录
./scripts/init-secrets.sh
```

这个脚本是幂等的：

1. 没有 `.env` 就从 `.env.example` 复制；
2. `CLIPROXY_API_KEY` 为空就本地随机生成（`sk-local-…`），**不需要你提供**；
3. `OPENCODE_GO_API_KEY` 为空就用**隐藏提示（不回显）**向你索取；
4. 把同一个 `CLIPROXY_API_KEY` 渲染进 `cliproxyapi/config.yaml`；
5. 两个文件都 `chmod 600`。

它只报告「已设置 / 长度」，**从不回显任何密钥值**。

### Codex 订阅登录（只需一次）

CLIProxyAPI 需要一个 OAuth 凭据才能代表你调用订阅。**必须用设备码流程**：

```bash
cd /path/to/local-llm-gateway    # 项目根目录

tail -f /dev/null | cliproxyapi \
  -config "$PWD/cliproxyapi/config.yaml" \
  -codex-device-login
```

它会打印一个 URL 和一个设备码：

```
Codex device URL: https://auth.openai.com/codex/device
Codex device code: XXXX-XXXX
```

浏览器打开那个 URL、输入设备码、授权即可。成功后凭据落在 `~/.cli-proxy-api/codex-<hash>-<email>-plus.json`。
**把权限收紧**（CLIProxyAPI 默认写成 644）：

```bash
chmod 700 ~/.cli-proxy-api && chmod 600 ~/.cli-proxy-api/*.json
```

> **不要用 `-codex-login`。** 那条路要在 `localhost:1455` 接 OAuth 回调，需要进程长时间存活，
> 而且进程会在 stdin EOF 或命令结束时退出，浏览器就会报「localhost 拒绝了我们的连接请求」。

---

## 4. 启停

### 前台手跑（调试用）

```bash
./bin/start.sh        # 启动两个服务，等 Switchyard 就绪
./bin/status.sh       # 端口 + launchd 状态 + 健康检查 + 客户端配置
./bin/logs.sh         # 跟随日志
./bin/restart.sh      # 重启两个服务
./bin/stop.sh         # 停两个服务
```

`./bin/restart.sh cpa` 只重启 CLIProxyAPI（遇到 DNS 缓存卡住时用它，见「已知坑」第 17 条），
`./bin/restart.sh sy` 只重启 Switchyard。

### launchd 常驻（推荐日常使用）

```bash
./bin/install-agents.sh     # 装代理：开机自启 + 崩溃自动重拉
./bin/status.sh
./bin/uninstall-agents.sh   # 卸载
```

装好 launchd 之后 `./bin/start.sh` / `./bin/stop.sh` 会自动走 `launchctl` 分支。

---

## 5. 客户端接入

本节内容不用回来翻文档：`./bin/start.sh` 和 `./bin/status.sh` 结束时都会打印一遍，
也可以随时单独打印：

```bash
./bin/config-hints.sh          # 完整版
./bin/config-hints.sh brief    # 只打印可直接复制的命令
./bin/status.sh brief          # 状态摘要 + 精简版配置
```

下面几段是同一份内容的手写说明（改端口/模型名时，`bin/config-hints.sh` 与本节要一起改）。

Switchyard 同时讲三种协议，所以三类客户端都能直接连。**入站不需要鉴权**（只绑回环），
但很多客户端强制要求填一个 key，随便填一个非空值即可。

### Cursor

Settings → Models → OpenAI API：
- **Base URL**：`http://127.0.0.1:4000/v1`
- **API Key**：任意非空（例如 `local`）
- **Model**：`switchyard`（自动分层）；想强制走某一层就用 `switchyard-capable` / `switchyard-efficient`

### Claude Code

```bash
ANTHROPIC_BASE_URL=http://127.0.0.1:4000 ANTHROPIC_AUTH_TOKEN=local ANTHROPIC_MODEL=switchyard claude
```

已实测：`claude -p "只回答两个字：收到"` 返回 `收到`。走 `/v1/messages`（Anthropic 协议）；
`ANTHROPIC_AUTH_TOKEN` 只是占位，Switchyard 不校验这个头。

### Codex CLI

Codex CLI **不认 `OPENAI_BASE_URL`**（它的二进制里没有这个环境变量），必须走 `model_providers` 配置。
为了不动你现有的 `~/.codex/config.toml`（里面是你的订阅登录态），用独立的 `CODEX_HOME`：

```bash
mkdir -p ~/.codex-gateway && cat > ~/.codex-gateway/config.toml <<'EOF'
model = "switchyard"
model_provider = "localgw"

[model_providers.localgw]
name = "localgw"
base_url = "http://127.0.0.1:4000/v1"
env_key = "LOCAL_GW_KEY"
wire_api = "responses"
EOF

CODEX_HOME=~/.codex-gateway LOCAL_GW_KEY=local codex exec -c sandbox_mode="read-only" \
  -c approval_policy="never" "只回答两个字：收到"
```

已实测返回 `收到`。会打印一条 `Model metadata for switchyard not found` 的告警 —— 无害，
因为 `switchyard` 是网关自己的路由名，不在 Codex 的模型目录里。

想做成一个随时可用的别名：

```bash
alias codex-gw='CODEX_HOME=$HOME/.codex-gateway LOCAL_GW_KEY=local codex'
```

（别名要写进 shell rc 是你自己的事 —— 部署过程刻意没有改任何 shell rc。）

### 脚本 / curl

```bash
curl -sS http://127.0.0.1:4000/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"switchyard","messages":[{"role":"user","content":"hello"}]}'
```

---

## 6. 验证

一键健康检查（同时会打印客户端接入配置，`brief` 参数只打印可直接复制的命令）：

```bash
./bin/status.sh
```

### 6.1 CLIProxyAPI 直连（确认订阅通道通）

```bash
KEY="$(grep -m1 '^CLIPROXY_API_KEY=' .env | cut -d= -f2-)"
curl -sS http://127.0.0.1:8317/v1/models -H "Authorization: Bearer $KEY"
```

列出订阅里可用的模型。当前返回 12 个：

```
gpt-6-astra   gpt-5.6-sol    gpt-5.6-luna   gpt-5.6-terra
gpt-5.5       gpt-5.3-codex-spark          codex-auto-review
gpt-image-1.5 gpt-image-2    gpt-image-2.5  gpt-image-2.5-flare  gpt-image-2.5-sunburst
```

未鉴权访问必须是 `401`（证明口令生效）。

efficient 侧的直连核对（`deepseek-v4.1-flash` 已确认在 OpenCode Go 的模型清单里）：

```bash
set -a; . ./.env; set +a
curl -sS https://opencode.ai/zen/go/v1/models \
  -H "Authorization: Bearer $OPENCODE_GO_API_KEY" | python3 -m json.tool | head -n 40
```

`routes.toml` 里 `targets.efficient.id` 必须与这份清单中的某一项**逐字一致**，
否则会拿到 `Invalid API key` 或 `model not found`。

### 6.2 Switchyard 分层路由

分层不是按「字数多少」判断的，是按**工具执行信号**判断的。所以随手发一句自然语言
（哪怕句子很长、要求很复杂）并不会升级到 capable —— 没有工具结果，路由器就没有依据。
它按 `recent_turn_window = 3` 只看**最近 3 条 tool result**。

先造四个可复现的请求体：

```bash
./scripts/gen-routing-fixtures.py          # 默认写到 /tmp/req_{simple,settled,complex_a,complex_b}.json
```

依次发出去，观察 `served_model`：

```bash
for T in simple settled complex_a complex_b; do
  printf '%-11s ' "$T"
  curl -sS http://127.0.0.1:4000/v1/chat/completions \
    -H 'Content-Type: application/json' --data-binary "@/tmp/req_$T.json" \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["model"])'
done
```

预期结果：

| 用例 | 场景 | 期望 served_model |
|---|---|---|
| `simple` | 单条自然语言，无工具活动 | `deepseek-v4.1-flash`（efficient） |
| `settled` | 刚改完代码、测试通过、无错误 | `deepseek-v4.1-flash`（efficient） |
| `complex_a` | 失败测试 + 深轮次里只读不写 | `gpt-6-astra`（capable） |
| `complex_b` | 构建 OOM 被杀 | `gpt-6-astra`（capable） |

### 6.3 看分层决策

```bash
curl -sS http://127.0.0.1:4000/v1/stats; echo
tail -n 5 logs/routing.jsonl
curl -sS http://127.0.0.1:4000/metrics | grep switchyard_requests_total
```

`/v1/stats` 有两处可看：

- `models` 段：按**实际服务的模型**统计，两类模型都在这里。
- `tiers` 段：按**层**统计，`strong` / `weak`。

`logs/routing.jsonl` 每行一条记录，关键字段是 `model` 和 `tier`：

```
ts=...  model=deepseek-v4.1-flash  tier=''        prompt=  40 completion=  51   # simple：落空到默认层
ts=...  model=deepseek-v4.1-flash  tier='weak'    prompt= 222 completion=  64   # settled：信号显式降级
ts=...  model=gpt-6-astra          tier='strong'  prompt= 771 completion=1214   # complex_a：信号显式升级
ts=...  model=gpt-6-astra          tier='strong'  prompt= 439 completion= 971   # complex_b：硬升级
```

**`tier` 为空字符串是有含义的，不是 bug。** 它表示这一轮信号没有形成决定，
路由器**弃权（fall open）**并按 `picker` 落在了默认层。因此：

- `tier="strong"` / `"weak"` = 信号或硬规则明确选的层；
- `tier=""` = 弃权后落到默认层（当前配 `efficient_first`，所以是 efficient）；
- `/v1/stats` 的 `tiers` 段**只统计前两类**，弃权那部分只出现在 `models` 段。
  想核对总账就比对 `models[*].calls` 之和与 `total_requests`。

### 6.4 配置校验（不绑端口）

```bash
set -a; . ./.env; set +a
"$HOME/.cargo/bin/switchyard-server" --config routes.toml --dry-run
# 期望：server OK: switchyard, switchyard-capable, switchyard-efficient
```

### 6.5 证明密钥没入库

```bash
./scripts/check-no-secrets.sh
```

检查 9 项：敏感文件被 gitignore、未被 git 跟踪、待发布文件无密钥模式、`.env` 的真实值不出现在待发布文件、
各 `logs/` 目录无密钥、**Git 历史无密钥模式**、**敏感文件从未入库（全历史）**、
**待发布清单无敏感路径**、**待发布文件与历史无家目录路径/邮箱**。
只打印文件名和计数，**从不打印命中内容**。

---

## 7. 路由决策规则（想预测行为就读这节）

`stage_router` 的打分公式（来自 `switchyard-libsy 0.2.0` 的 `src/algorithms/util/stage.rs`）：

```
raw  = 0.10 × (severity/0.7 + spinning + exploring − production_intensity)
conf = |tanh(5 × raw)|
```

四个维度都从**工具调用与工具结果**里算，全部只看最近 `recent_turn_window` 条（当前 3）：

| 维度 | 取值 |
|---|---|
| `severity` | 最近 3 条 tool result 匹配错误表的最高严重度：`0.3` 非零退出 / `0.7` 硬错误 / `1.0` 关键 |
| `spinning` | `turn_depth ≥ 8` 且最近窗口内**既不产出也不调查**（纯空转） |
| `exploring` | `turn_depth ≥ 8` 且最近窗口内**只读或只列计划、不写不改** |
| `production_intensity` | 最近窗口内 `(write + edit)` 占全部工具操作的比例 |

判定按顺序执行，**先命中先返回**：

1. **硬升级** → capable：`severity ≥ 1.0`（OOM、连接被拒等）或命中上下文压缩标记。
2. **硬降级** → efficient：测试通过 **且** 最近刚写过/改过代码 **且** 窗口内无错误。
3. **打分**：`conf ≥ confidence_threshold`（当前 `0.5`）才按 `raw` 的符号取层。
4. **落空**：以上都不成立则弃权，回落到 `picker` 的默认层（当前 `efficient_first` → efficient）。

匹配的关键词表（摘自源码）：OOM 类是 `out of memory` / `memoryerror` / `cannot allocate memory`；
连接类是 `connection refused` / `econnrefused`；硬错误类有 `traceback (most recent call last)`、
`assertionerror`、`valueerror:`、`syntaxerror:`、`modulenotfounderror:`、`filenotfounderror:`、
`no such file or directory`、`timed out` 等；非零退出类是 `exit code 1` / `returned non-zero`。
工具名决定它是读还是写：`${Read, View, read_file, search_files}` 算读，
`${Write, create_file, write_file}` 算写，`${Edit, MultiEdit, str_replace, patch}` 算改，
`Bash` 类则按命令内容判断（`cat >`、`sed -i` 等算写/改）。

**三个反直觉点，配置调优时最容易踩：**

- **单个硬错误单独出现时不足以升级。** `severity = 0.7` 单独给 `conf = tanh(0.5) = 0.462 < 0.5`，
  恰好卡在阈值下面。必须两轴互印证（错误 **加上** 深轮次里只读不写），或者命中硬升级。
- **错误落在窗口外就完全失效。** `severity` 只看最近 3 条 tool result。第 4 条之前的失败堆栈
  对路由没有任何影响 —— 这条在真实长会话里非常常见。
- **`turn_depth < 8` 时 `spinning` / `exploring` 恒为 0**，短会话里只剩 `severity` 一个轴能用，
  于是几乎永远走第 3/4 步。想让短会话也能升级，要么调低 `confidence_threshold`，
  要么给 `routes.switchyard` 配上可选的 `llm_fallback`（judge 兜底）。

`confidence_threshold` 的经验读法：`~0.3` 一个信号就升级，`~0.5` 需要一个半，`~0.7` 需要两个互印证。

想看到弃权原因和每次的分数，把日志级别打开再发一次请求：

```bash
RUST_LOG=switchyard_server=debug,libsy=debug ./bin/run-switchyard.sh
```

---

## 8. 已知坑

1. **`nohup ... &` 起的进程会被回收。** 在 Cursor 的终端里用 `nohup` / `&` 脱离终端的进程，
   会在这条命令结束时被杀掉。要常驻就用 `launchd`（`bin/install-agents.sh`）或 Cursor 托管的后台任务。

2. **Codex 登录必须走设备码。** `-codex-login` 依赖 `localhost:1455` 回调 + 进程存活，
   在非交互环境下必然失败（浏览器报「localhost 拒绝了我们的连接请求」）。用 `-codex-device-login`。

3. **`-codex-login` 的回调服务器临时绑 `*:1455`。** 不是 `127.0.0.1`。只在登录那几十秒存在，
   但仍建议登录时不要在不可信网络上。设备码流程没有这个问题。

4. **`~/.cli-proxy-api/*.json` 默认权限 644。** CLIProxyAPI 自己写成 world-readable，
   里面是订阅的 refresh token，必须手动 `chmod 600`。

5. **订阅凭证是高价值目标。** 它等价于你的 ChatGPT 计划登录态。
   `~/.cli-proxy-api` 和 `.env` 都不要备份到公开位置、不要贴给任何人。CLIProxyAPI 只在回环监听，
   这是它能安全留在本机的前提。

6. **不要指望 CLIProxyAPI 与 Codex CLI 共用同一个 refresh token。** 设备码登录会新建一份独立授权，
   所以不会影响你已有的 Codex CLI / ChatGPT.app 登录态；反过来，如果手动把 `~/.codex/auth.json`
   复制过去，两处刷新时可能互相把对方踢下线。

7. **`.gitignore` 的 `**/*secret*` 会误伤自己的脚本。** 它会把 `scripts/init-secrets.sh`、
   `scripts/check-no-secrets.sh` 也排除掉，已用 `!` 例外修回。

8. **不要在链路里加代理。** 所有包装脚本都显式设 `NO_PROXY=127.0.0.1,localhost`，
   `cliproxyapi/config.yaml` 里 `proxy-url` 留空。回环请求本来就该直连；
   加了代理会让本机请求绕远路，还会掩盖 §8 第 17 条那类解析问题。

9. **Switchyard 是 pre-1.0，API 会变。** 当前锁定 `switchyard-server 0.2.0`，
   用 Rust 1.96.1 工具链编译安装（`cargo +1.96.1 install --locked switchyard-server --version 0.2.0`）。
   升级前先跑 `--dry-run` 验证 `routes.toml` 还认不认。

10. **`routes.toml` 里的模型 id 要与上游实际可用的一致。**
    capable 的 id 来自 `GET http://127.0.0.1:8317/v1/models`；
    efficient 的 id 要与你 OpenCode Go 订阅里实际有的模型一致，猜错会得到 `Invalid API key` 或 `model not found`。

11. **`/v1/stats` 的 `tiers` 段只统计「信号明确决策」的轮次。** 弃权后落到默认层的那些轮次
    不会出现在 `tiers` 里（`routing.jsonl` 里它们的 `tier` 是空字符串）。
    真实会话里弃权非常常见，所以**不要拿 `tiers.weak.calls` 当作 efficient 的总量**，
    要核对就用 `models[*].calls` 之和对比 `total_requests`。
    用 `switchyard-capable` / `switchyard-efficient` 直通时 `tiers` 恒为空，只能看 `models` 段。

12. **自然语言写「这是个很复杂的任务」不会升级。** 分层只认工具信号，
    没有 tool call / tool result 的请求一律弃权回落到默认层。
    手动测路由时不要用一句话去试，用 `scripts/gen-routing-fixtures.py` 造的多轮请求。

13. **登录/首次配置类的一次性命令，别用 `nohup ... &`。** 它们会和常驻服务一样被回收。
    真正常驻的只有 launchd 管的两个服务（`bin/install-agents.sh`）。

14. **Codex CLI 不认 `OPENAI_BASE_URL`。** 这是最容易踩的一个：它只从 `model_providers`
    配置读 base URL，环境变量里没有这个开关。别按 OpenAI SDK 的习惯去设它，会静默连回官方端点。

15. **`codex exec` 会打印 `Model metadata for switchyard not found`。** 因为 `switchyard`
    是网关的路由名而不是真实模型名，Codex 的模型目录里当然没有。只是告警，不影响调用。

16. **真实客户端的首轮请求几乎总是落到 efficient。** Claude Code 的系统提示约 24k tokens，
    但里面没有任何 tool result，打分器无依据可判 → 弃权 → 回落到 `efficient_first`。
    分层只在**工具跑起来之后**才真正开始起作用，第一轮落到便宜模型是设计如此，不是配置错了。

17. **`dial tcp <某个不对的 IP>:443: operation timed out` 要重启 CLIProxyAPI。**
    在 chatgpt.com 解析被间歇性污染的网络里，CLIProxyAPI 会把一份错的解析结果缓存到进程里，
    之后一直连那个死地址。典型症状：日志报 `utls: dial upstream: dial tcp 31.13.75.5:443:
    connect: operation timed out`（`31.13.x.x` 是 Meta 的地址段，不可能是 chatgpt.com），
    而此时 `dig chatgpt.com` 返回的是正确的 Cloudflare IP。Go 运行时不会自动丢掉失败过的地址，
    只能重启进程刷新：

    ```bash
    ./bin/restart.sh cpa        # 等价于 launchctl kickstart -k gui/$(id -u)/com.local.cliproxyapi
    ```

    注意这**不是**配置问题，也不是网络完全不通 —— 是解析结果被换掉了。
    本部署刻意不引入代理来绕过它，所以这条通路依赖你的网络环境能稳定解析到 chatgpt.com。

18. **CLIProxyAPI 的错误日志会把整个请求体落盘。** `cliproxyapi/logs/error-*.log` 是请求失败时的转储，
    里面除了 `Authorization: Bearer <本机口令>`，还有**完整的客户端请求体**（系统提示、对话内容），
    单个文件可达数百 KB。`logs/` 与 `cliproxyapi/logs/` 都已 gitignore，不会随发布出去；
    但这些文件等同于你的对话记录，排查完可以直接删掉，也别跟着目录一起打包外传。

---

## 9. 第三方组件与许可

本仓库是**部署脚本 + 配置模板 + 运维笔记**，不含上游服务的源码，也不重新分发它们的二进制；
所有上游都从官方渠道自行安装（见文首「环境要求」）。它们各自独立授权，请分别遵守：

| 组件 | 在本项目里的作用 | 许可与来源 |
|---|---|---|
| CLIProxyAPI | 把 Codex 等订阅封装成本机 OpenAI 兼容端点（`127.0.0.1:8317`） | MIT · Copyright (c) Luis Pater / Router-For.ME · <https://github.com/router-for-me/CLIProxyAPI> |
| Switchyard（`switchyard-server`、`switchyard-libsy`） | 分层路由服务器与 `stage_router` 算法库（`127.0.0.1:4000`） | Apache-2.0 · NVIDIA Corporation · <https://github.com/NVIDIA-NeMo/Switchyard> |
| Codex / ChatGPT 订阅 | capable 层的上游模型来源 | OpenAI 服务条款 |
| OpenCode Go | efficient 层的上游模型来源 | 该服务自身的条款 |
| Cursor / Claude Code / Codex CLI | 被接入的客户端，不属于本项目 | 各自许可 |

本仓库自身以 **MIT** 许可发布，全文见 `LICENSE`。

§7 里 `stage_router` 的打分公式与关键词表摘录自 `switchyard-libsy 0.2.0` 源码（Apache-2.0，许可全文见上游仓库），
只用于解释行为；需要权威定义请以上游源码为准。

---

## 10. 免责与使用边界

- **非官方**：本项目与 OpenAI、NVIDIA、OpenCode、Anthropic、Cursor 等公司及其产品没有隶属、赞助或背书关系；
  文中出现的产品名仅为说明用途，商标归各自所有者。
- **上游条款自负**：把订阅凭据（ChatGPT 计划、OpenCode Go 等）转换成通用 API 端点再供其他客户端调用，
  可能受到上游服务条款的限制。请先确认你所用账号的条款允许，再照本文部署；作者不对账号风控或封禁负责。
- **只用于本机单用户**：网关自身**没有入站鉴权**、两个端口都只绑 `127.0.0.1`（见 §1）。
  不要改成 `0.0.0.0`，也不要部署在共享机器或多人可访问的网段上。
- **凭据是你的责任**：仓库不含任何密钥（`scripts/check-no-secrets.sh` 可自查）。属于你自己的高价值文件有
  `.env`、`cliproxyapi/config.yaml`、`~/.cli-proxy-api/*.json` 三处 —— 别提交、别外传、别放进公开备份；
  一旦怀疑泄漏，请到上游重新签发。
- **用 git 发布，不要打包目录**：`.env`、`cliproxyapi/config.yaml`、`logs/`（含 `cliproxyapi/logs/` 的请求转储）
  就躺在工作目录里，把整个文件夹压成 zip 发给别人等同于泄漏凭据与对话记录。分享与备份一律走 `git push`；
  发布前先跑 `./scripts/check-no-secrets.sh`（含 Git 历史扫描）。
- **网络前提**：capable 层要求本机能稳定直连 `chatgpt.com`（§8 第 17 条列了常见的解析失败形态）。
- **无担保**：按 MIT 条款「as is」提供，作者不承担使用或误用造成的任何损失。
