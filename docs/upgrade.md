# Moving to v2 without stopping v1 / 保留旧版，独立试用 v2

Use a **new checkout**, not the working directory of a live service. Leave the old
processes, login agents, configuration and credentials in place. Do not copy or
source an old `.env`, `routes.toml`, proxy configuration, logs or `.runtime/`.
v2 runs in the foreground and does not manage an existing deployment.

## 1. Try the console first

From the new project root, with Bash and Python 3.11+ (`python3` on `PATH`):

```sh
./install.sh --web-only
./start.sh --no-autostart --port 14010 --gateway-port 14000 --backend-port 14001
```

`--web-only` only checks Python; it does not compile, download, or start anything.
`--no-autostart` opens the console without starting the last applied deployment.
Add `--no-browser` to open the displayed local address yourself. Use the console
token privately. Without an interactive terminal, retrieve it locally from
`.runtime/console/access.token`; never put it in command arguments or logs.

These loopback ports are examples. Choose three **distinct, unused** ports and
reuse the flags on every start. Defaults are `4010` for the console, `4000` for
the client gateway, and `4001` for the internal backend. If a port is busy,
choose another; don't stop its owner. Use a separate checkout per instance.

## 2. Configure, build, then switch one client

1. Enter provider endpoints, model IDs and credentials in the console. For Codex,
   supply your own authenticated, local OpenAI-compatible endpoint (e.g. a
   separately managed CLIProxyAPI). Run and authenticate it independently. Never
   point it back at this gateway, the console or the internal backend.
2. Preview and save a draft. The managed workspace is
   `.runtime/console/workspace.json`; `.runtime/deployments/` contains generated
   versions, not files to edit. Keep the entire `.runtime/` private.
3. Press **Ctrl+C** in the v2 terminal. Build [Lite](native.md) on macOS arm64 or
   Linux, then reopen on the same ports:

   ```sh
   ./install.sh
   ./start.sh --port 14010 --gateway-port 14000 --backend-port 14001
   ```

   `./install.sh --lite` is equivalent. Native dependencies may need a network
   connection on the first build. Lite does not download model weights. For the
   optional local decision model on Apple silicon (macOS 14+), review the
   [requirements and terms](decision.md) first. Only for eligible personal,
   non-commercial evaluation use `./install.sh --full --personal-evaluation`.
4. Review, apply and verify in the console before changing a client. With the
   example ports, the OpenAI-compatible base URL is `http://127.0.0.1:14000/v1`.
   Use the model name and authentication settings shown for this deployment.
   Record the client's old settings before changing them. To switch back, restore
   those settings and stop only the new instance with **Ctrl+C**.

`./bin/start.sh` forwards to `./start.sh`. A normal restart can load the last
applied version, not a newer draft. See status and logs in that instance's
console. For a restart press **Ctrl+C** and repeat the same start command. Closing
a browser tab does not stop the process. The legacy status, logs, stop, restart,
agent and secret setup scripts only explain the migration; they do not act on
services. Retire the old deployment separately only after confirming the cutover.

## 中文速查

- 请在**新目录**操作，保留旧服务、登录项和配置，不复制或加载旧 `.env`、代理配置或运行目录。先按第 1 节运行两条命令；`--web-only` 只检查 Python，`--no-autostart` 只打开配置台，不恢复上次部署。加 `--no-browser` 可手动打开页面。无交互终端时，从本机 `.runtime/console/access.token` 获取访问令牌，不要写进命令参数或日志。
- 控制台、客户端网关、内部后端默认端口依次为 `4010`、`4000`、`4001`。并行试用时每次都传入三个不同的空闲端口。示例中客户端填 `http://127.0.0.1:14000/v1`，不要连接控制台或内部后端。端口冲突时换端口，不要结束其他进程。
- 在 Web 中重新录入供应商、密钥和模型。要接入 Codex，先自行运行并认证本机 OpenAI 兼容服务，再填写其地址。保存草稿后，在新终端实例按 **Ctrl+C**，按第 2 节编译并重启。默认 Lite 不下载模型权重。Full 请先阅读[许可及平台要求](decision.md)，仅限符合条件的个人非商业评估。
- 在 Web 中预览、应用、验证，再切换一个客户端。正常启动恢复上次已应用版本，不会自动应用新草稿。状态和日志在当前控制台查看；停止请在对应终端按 **Ctrl+C**。切回旧版只需恢复客户端原设置并停止新实例。请妥善保护 `.runtime/`，不手改生成文件。
