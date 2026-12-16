# Switchyard Gateway v2

[English](README.md) · **简体中文** · [Web 使用说明](docs/web.md) · [旧版迁移](docs/upgrade.md) · [隐私与安全](SECURITY.md)

把多个模型服务接到一个本机地址。在 Web 里配置供应商、模型分组和路由策略，客户端只需填一次 `switchyard-default`。之后切换默认模式，在网页里应用即可。

**仅适用于可信的单用户设备。** 控制台需要授权，推理接口仅绑定本机回环地址，不校验本机调用方的身份。请勿对外开放或在共享主机上运行。

## 首次启动

在新解压或克隆的目录里操作。macOS 或 Linux 需要 Bash、Python 3.11+；实际运行网关还需要 Rust/Cargo 1.96.1、C 编译器、链接器和 `patch`。首次构建需下载公开依赖，详见[原生安装说明](docs/native.md)。

```bash
./install.sh --lite
./start.sh
```

启动后会打开 Web 控制台，请保留终端。如果只想先看配置页，执行 `./install.sh --web-only` 和 `./start.sh --no-autostart`，可以先保存，完成原生构建后再应用。

已有网关在运行？使用独立目录和三个空闲端口，**每次启动都带上相同的端口参数**。例如：

```bash
./start.sh --port 14010 --gateway-port 14000 --backend-port 14001 --no-autostart
```

## 在 Web 里配好第一条路由

1. **供应商与模型**：选择预设或自定义连接，填写 API 地址、协议和密钥。支持 OpenAI Chat Completions、OpenAI Responses 和 Anthropic Messages。接入本地 Codex 代理时，请先单独运行并登录代理服务。
2. **查询模型**，或**手动添加模型**：填写供应商真实的模型 ID，选低成本组或高级组。组内优先级数字越小越靠前。代码助手通常需要工具调用，请按实际能力勾选工具和图像输入。
3. **模式与接入**：选择默认模式。只有一组时建议直接选对应的固定组；两组都可用时，先试策略路由。
4. **预览更改 → 保存配置 → 应用并启动**：预览会列出变更和缺失项。保存只写本机，应用才会切换运行配置，可能中断正在进行的请求。
5. **测试默认入口**：确认后发送一条简短的真实请求，可能计费。到「运行日志」核对实际调用的模型，然后复制接入地址和默认模型 ID 到客户端。

也可以在「导入与导出配置」中载入[双组示例](examples/two-groups.json)。示例使用保留域名和虚构模型，需换成自己的服务地址、密钥和模型 ID。导入只生成草稿；导出不含供应商密钥，仍含地址、模型名称等配置。

## 五种模式

| 模式 | 模型 ID | 怎么选 |
| --- | --- | --- |
| 策略路由 | `switchyard-policy` | 用 Switchyard 0.2.0 原生规则识别任务信号。默认走低成本组，关键异常等信号可升级。 |
| 低成本组 | `switchyard-efficient` | 只在低成本组内尝试。 |
| 高级组 | `switchyard-capable` | 只在高级组内尝试。 |
| 决策路由 | `switchyard` | Full。本机决策模型给出分数，达到升级门槛或决策失败时选高级组。 |
| 协同 | `switchyard-synergy` | Full。低成本组执行；显式允许后，Chat 请求可按需请高级组提供文字建议。 |

Lite 自带前三种；Full 包含全部五种。`switchyard-default` 是默认模式的别名。策略与决策的跨组回退、协同的跨组回退分别控制，初始均关闭。固定组始终不跨组。模型行「直连与计价」可复制单模型入口。

### 可选：启用 Full

在「模式与接入」选择 Full，填入已启动的本地 System One 兼容决策服务地址；或者在 Apple Silicon、macOS 14+ 安装可选托管组件后勾选「由网关启动本地决策服务」。

StartLux 权重采用 **CC BY-NC 4.0**。请先阅读[决策服务与许可说明](docs/decision.md)。仅在符合个人非商业评估条件并接受许可时执行 `./install.sh --full --personal-evaluation`。Lite 不下载权重。

## 客户端只配一次

| 字段 | 默认值 |
| --- | --- |
| Base URL | `http://127.0.0.1:4000/v1`，自定义端口以控制台为准 |
| 模型 ID | `switchyard-default`，也可填表中的固定 ID |
| API Key | 客户端强制要求时填 `local` 占位，供应商密钥只放在控制台 |

网关支持 `GET /v1/models`、`GET /health`，以及 `POST /v1/chat/completions`、`/v1/responses`、`/v1/messages`。具体工具和图片支持取决于上游。默认 `4010` 是控制台，`4001` 是内部转发服务，都不是客户端入口。

## 修改、恢复与隐私

- **路由策略 → 运行与恢复**：查看运行版本，停止网关，或回滚上一份保存配置。回滚后需另行应用。关网页不会停止服务。终端 Ctrl+C 退出控制台及其子进程。正常重启恢复上次应用成功的版本；从 Web 停止后不再自动启动。
- 密钥以明文写入本机私有配置，上一份配置与运行快照也可能包含旧密钥。请勿分享 `.runtime/` 和 `logs/`。执行模型接收原始请求；顾问摘录的规则脱敏可能漏掉姓名和业务信息。顾问转录默认关闭。
- 日志中的费用来自[带日期的参考价](reference-prices.json)，只估算能核对价格及用量的调用，不能替代账单。

```bash
# 完成 Lite 构建后，使用合成数据和临时回环服务验收
python3 -B scripts/test-all.py
# 在完整的 Git 克隆中检查工作区、暂存内容和可达历史
bash scripts/check-no-secrets.sh
```

[更新记录](CHANGELOG.md) · [本机操作指南](docs/web.md) · [上游归属与补丁](docs/native.md)

这是独立项目。网关原创代码采用 [MIT](LICENSE) 许可；Switchyard 上游及派生补丁遵循 [Apache-2.0](native/LICENSE) 和[上游声明](native/NOTICE)。第三方依赖、模型和服务各自适用其使用条款。
