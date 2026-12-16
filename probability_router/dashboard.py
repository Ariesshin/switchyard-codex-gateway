"""Generate a self-contained, escaped HTML snapshot of routing metadata."""
import argparse
from collections import Counter, deque
from datetime import datetime
from html import escape
from pathlib import Path
import json
from .route_log import detail, decision_text, state_of, seconds
from . import stage_policy

ROOT = Path(__file__).resolve().parents[1]


def render(events):
    successful = sum(e.get('transport_succeeded') is True for e in events)
    errors = sum(bool(e.get('errors')) and e.get('transport_succeeded') is not True for e in events)
    automatic = [e for e in events if e.get('requestmodel') == 'switchyard']
    policy = [e for e in events if e.get('requestmodel') == stage_policy.MODEL_ID]
    measured = [e['routing_latency_ms'] for e in automatic if e.get('probabilities') and type(e.get('routing_latency_ms')) in (int, float)]
    cards = []
    for e in reversed(events):
        attempts = [a for a in e.get('attempts', []) if isinstance(a, dict)]
        label = escape(state_of(e))
        chain = []
        for a in attempts:
            status = a.get('status')
            color = 'ok' if status == 200 and not a.get('error') else 'bad'
            chain.append('<span class="node '+color+'">'+escape(str(a.get('candidate', '?'))) + '<small>HTTP '+escape(str(status or '未知'))+'</small></span>')
        score = escape(decision_text(e))
        cards.append('<article><header><b>'+escape(str(e.get('requestmodel','?')))+'</b><span>'+label+'</span></header><p>选组：'+escape(str(e.get('tier') or '未知'))+' · '+score+' · 路由 '+escape(seconds(e.get('routing_latency_ms')))+' s</p><div class="chain">'+'<span>→</span>'.join(chain)+'</div><details><summary>耗时、token、缓存与错误详情</summary><pre>'+escape(detail(e))+'</pre></details></article>')
    mean = f'{sum(measured)/len(measured)/1000:.2f} s' if measured else '未知'
    bars = ''
    for mode, records in [('决策路由', automatic), ('策略路由', policy)]:
        tiers = Counter(str(e.get('tier') or '未选组') for e in records)
        bars += ''.join('<div class="barrow">'+mode+' · '+escape(tier)+f'<div class="bar" style="width:{100*count/len(records):.1f}%"></div><b>{count}</b></div>' for tier,count in tiers.items())
    return '''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width"><title>Switchyard 决策日志</title><style>
body{background:#0c1323;color:#dce7fa;font:15px system-ui;margin:0;padding:28px;max-width:1200px;margin:auto}h1{margin-bottom:6px}.muted{color:#9aacc5}section{display:flex;gap:16px;flex-wrap:wrap;margin:24px 0}.metric,article{background:#172238;border:1px solid #2c3c56;border-radius:14px;padding:18px}.metric{flex:1;min-width:130px}.metric b{display:block;font-size:28px;margin-top:10px}article{margin:15px 0}header{display:flex;justify-content:space-between;gap:20px}header span{color:#9aacc5}.chain{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin:18px 0}.node{padding:10px;border-radius:8px;background:#23354d}.node small{display:block;margin-top:5px}.ok{border-left:4px solid #44c7a0}.bad{border-left:4px solid #f6ad55}details{color:#b8cae1}pre{white-space:pre-wrap;overflow-wrap:anywhere;font:13px/1.7 monospace}.barrow{display:flex;align-items:center;gap:12px;margin:8px}.bar{height:12px;background:#63a2ff;border-radius:6px}summary{cursor:pointer}</style>
<h1>Switchyard · 决策日志</h1><div class="muted">本地只读快照 · '''+escape(datetime.now().astimezone().isoformat(timespec='seconds'))+'''</div><p class="muted">每卡是一条网关请求，客户端重试单独计数。HTTP 200 不等于完整成功。原始分数不是校准后的成功概率。此页不包含提示正文或鉴权。</p><section>'''+''.join('<div class="metric">'+name+'<b>'+value+'</b></div>' for name,value in [('最近请求',str(len(events))),('传输已确认完成',str(successful)),('异常 / 待核实',str(errors)),('成功决策选组均值',mean)])+'</section><h2>自动入口选组</h2>'+bars+'<h2>请求与接力</h2>'+''.join(cards)+'</html>'


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--log',type=Path,default=ROOT/'logs/decisions.jsonl')
    p.add_argument('--output',type=Path,default=ROOT/'logs/route-dashboard.html')
    p.add_argument('-n',type=int,default=100)
    a=p.parse_args()
    if not 1<=a.n<=1000:p.error('n must be 1..1000')
    events=deque(maxlen=a.n)
    if not a.log.is_file():
        p.error('还没有决策记录')
    with a.log.open(encoding='utf-8', errors='replace') as source:
        for line in source:
            if len(line)>1_000_000:continue
            try:e=json.loads(line)
            except (ValueError,RecursionError):continue
            if isinstance(e,dict) and isinstance(e.get('attempts'),list):events.append(e)
    a.output.parent.mkdir(parents=True,exist_ok=True)
    a.output.write_text(render(list(events)),encoding='utf-8')
    print('已生成决策日志快照：', a.output.name)

if __name__=='__main__':main()
