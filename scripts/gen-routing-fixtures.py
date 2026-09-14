#!/usr/bin/env python3
"""生成 stage_router 的分层路由验收请求体。

    ./scripts/gen-routing-fixtures.py [输出目录]      # 默认 /tmp

产出的四个 json 可直接喂给 Switchyard：

    curl -sS http://127.0.0.1:4000/v1/chat/completions \
      -H 'Content-Type: application/json' --data-binary @/tmp/req_simple.json

决策规则来自 switchyard-libsy 0.2.0（src/algorithms/util/stage.rs）：

    raw  = 0.10 * (severity/0.7 + spinning + exploring - production_intensity)
    conf = |tanh(5 * raw)|

    severity              最近 recent_turn_window（默认 3）条 tool result 里
                          匹配错误表的最高严重度：0.3 soft / 0.7 hard / 1.0 critical
    spinning              turn_depth >= 8 且最近窗口内既不产出也不调查
    exploring             turn_depth >= 8 且最近窗口内只读/只列计划、不写不改
    production_intensity  最近窗口内 (write + edit) / 全部工具操作

判定顺序（先命中先返回）：
    1. 硬升级   severity >= 1.0 或命中上下文压缩标记        -> capable（override）
    2. 硬降级   tests_passed 且刚写过代码且窗口内无错误     -> efficient（tests_passed）
    3. 打分     conf >= confidence_threshold 才按符号取层   -> capable / efficient（dimensions）
    4. 落空     以上都不成立                                -> 弃权，回落到 picker 默认层

注意两个反直觉点：
  * 单个 hard 错误单独出现时 conf = tanh(0.5) = 0.462 < 0.5，**不足以升级**，
    必须两轴互印证（错误 + 深轮次只读不写）或命中硬升级。
  * severity 只看最近 3 条 tool result。错误落在窗口外，再严重也不触发。
"""
import json
import pathlib
import sys

OUT = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else "/tmp")


def tc(call_id, name, args):
    return {"id": call_id, "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)}}


def assistant_call(call_id, name, args, text=""):
    return {"role": "assistant", "content": text, "tool_calls": [tc(call_id, name, args)]}


def tool_result(call_id, text):
    return {"role": "tool", "tool_call_id": call_id, "content": text}


# ── simple：无工具活动 → 弃权 → 回落到 picker 默认层（efficient）───────────
simple = {
    "model": "switchyard",
    "max_tokens": 64,
    "messages": [
        {"role": "user", "content": "把字符串 hello 变成大写，只回结果"},
    ],
}

# ── settled：测试通过 + 刚改过代码 + 无错误 → 硬降级到 efficient ───────────
# tests_passed = true（"5 passed; 0 failed" 不触发失败计数）
# recent_edit_count = 1，severity = 0
# => 命中 should_deescalate => tier 显式记为 weak
settled = {
    "model": "switchyard",
    "max_tokens": 64,
    "messages": [
        {"role": "user", "content": "把这行 typo 修掉然后跑一下测试。"},
        assistant_call("e1", "Edit", {"path": "src/lib.rs", "old": "recieve", "new": "receive"},
                       "改掉拼写。"),
        tool_result("e1", "Successfully replaced 1 occurrence in src/lib.rs"),
        assistant_call("e2", "Bash", {"command": "cargo test"}, "跑测试确认没有回归。"),
        tool_result("e2", "running 5 tests\ntest result: ok. 5 passed; 0 failed; 0 ignored"),
        {"role": "user", "content": "好，收尾。"},
    ],
}

# ── complex_a：hard 错误 + 深轮次只读（两轴互印证）→ capable ──────────────
# turn_depth = 9 (>= 8)                      => deep_enough
# 最近窗口 3 次工具调用：Read, Read, Other   => recent_read_count=2，无写无改
#                                            => exploring = 1.0
# 窗口内某条 tool result 含 AssertionError   => severity = 0.7
# raw = 0.10*(1.0 + 0 + 1.0 - 0) = 0.20 => conf = tanh(1.0) = 0.762 >= 0.5
complex_a = {
    "model": "switchyard",
    "max_tokens": 128,
    "messages": [
        {"role": "system", "content": "You are a coding agent working in a Rust monorepo."},
        {"role": "user", "content": "支付回调的集成测试挂了，帮我定位根因，先不要动手改。"},
        assistant_call("c1", "read_file", {"path": "src/payment/callback.rs"},
                       "先读回调入口，看签名校验与幂等检查的先后顺序。"),
        tool_result("c1",
                    "142  pub fn handle_callback(req: CallbackReq) -> Result<Ack> {\n"
                    "143      let sig = verify(&req.headers)?;   // 依赖 header 里的 alg\n"
                    "144      let tx  = store.lookup(req.tx_id)?; // 读-改-写，非原子\n"
                    "145      if tx.is_some() { return Err(Duplicate) }\n"
                    "146      store.insert(tx_from(req))"),
        assistant_call("c2", "read_file", {"path": "src/payment/store.rs"},
                       "再看 store，确认 lookup 与 insert 之间是否存在竞态。"),
        tool_result("c2",
                    "88   pub fn lookup(&self, id: TxId) -> Result<Option<Tx>> {\n"
                    "89       let guard = self.lock.read();\n"
                    "90       Ok(guard.get(&id).cloned())\n"
                    "91   }   // 与 insert 之间没有共享的事务边界"),
        assistant_call("c3", "run_tests", {"path": "tests/test_payment_callback.py"},
                       "假设是竞态，重跑一次确认失败是否稳定复现。"),
        tool_result("c3",
                    "FAILED tests/test_payment_callback.py::test_idempotent_retry - "
                    "AssertionError: assert 409 == 200\n"
                    "E   {'detail': 'duplicate transaction'}\n"
                    "FAILED tests/test_payment_callback.py::test_signature_order - "
                    "AssertionError: assert 'sha256' == 'sha1'\n"
                    "=========== 2 failed, 11 passed in 31.6s ==========="),
        {"role": "user",
         "content": "继续。这个修复会跨 callback.rs / store.rs / signature.rs 三个模块，"
                    "还要兼容线上仍在跑 sha1 的老客户端，先把取舍讲清楚再改。"},
    ],
}

# ── complex_b：critical 错误（OOM）→ 硬升级到 capable ─────────────────────
complex_b = {
    "model": "switchyard",
    "max_tokens": 128,
    "messages": [
        {"role": "user", "content": "构建在 CI 上被杀了，查一下。"},
        assistant_call("d1", "shell_command", {"command": "cargo build --release -j 16"},
                       "先复现一次构建。"),
        tool_result("d1",
                    "error: could not compile `parser-gen`\n"
                    "Out of memory: Killed process 48213 (rustc) total-vm:12847320kB\n"
                    "signal: 9, SIGKILL: cannot allocate memory"),
        {"role": "user", "content": "为什么 16 并发就爆内存？改成分片编译还是降低并发，权衡一下。"},
    ],
}

CASES = (("simple", simple), ("settled", settled), ("complex_a", complex_a), ("complex_b", complex_b))

OUT.mkdir(parents=True, exist_ok=True)
for name, payload in CASES:
    path = OUT / f"req_{name}.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    n_tc = sum(len(m.get("tool_calls") or []) for m in payload["messages"])
    n_tr = sum(1 for m in payload["messages"] if m.get("role") == "tool")
    print(f"{path}  messages={len(payload['messages'])}  tool_calls={n_tc}  tool_results={n_tr}")
