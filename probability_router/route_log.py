"""Read-only routing formatter, with optional local advisor question/answers."""
import argparse
import json
import os
import stat
from datetime import datetime
from pathlib import Path
import sys
import time
import unicodedata
from zoneinfo import ZoneInfo
from .pricing import ReferencePrices
from .production_stats import normalized
from . import stage_policy

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_LOG = ROOT / 'logs/decisions.jsonl'
STAMP = ZoneInfo('Asia/Shanghai')
TERMINAL_REASONS = ('stop', 'length', 'tool_calls', 'function_call', 'content_filter')


def width(text):
    return sum(2 if unicodedata.east_asian_width(c) in 'WF' else 1 for c in text)


def pad(text, size):
    return text + ' ' * max(0, size - width(text))


def number(value):
    return str(value) if type(value) in (int, float) else '未知'


def seconds(value):
    """Millisecond field rendered as seconds with two decimals."""
    return f'{value / 1000:.2f}' if type(value) in (int, float) else '未知'


def local_time(value):
    try:
        return datetime.fromisoformat(value).astimezone(STAMP).strftime('%m-%d %H:%M:%S')
    except (ValueError, TypeError):
        return '时间未知'


def usage_of(attempt):
    """Keep independently measured output, even with no usable input fields."""
    raw = attempt.get('usage')
    if not isinstance(raw, dict):
        return {}
    try:
        usage = normalized(raw) or {}
    except (TypeError, ValueError, KeyError):
        usage = {}
    # normalized() requires input fields. Output-only usage is still a real
    # measurement, not zero and not a reason to discard the whole attempt.
    for key in ('completion_tokens', 'output_tokens', 'output_counted'):
        if type(raw.get(key)) is int:
            usage['output_counted'] = raw[key]
            break
    return usage


def state_of(event):
    errors = [str(e) for e in event.get('errors') or []]
    if 'candidate_pool_exhausted' in errors:
        return '失败·候选耗尽'
    if event.get('transport_succeeded') is True:
        attempts = event.get('attempts') or []
        last = attempts[-1] if attempts and isinstance(attempts[-1], dict) else {}
        if last.get('error'):
            return '异常·' + str(last['error'])[:24]
        reason = last.get('finish_reason')
        return {
            'stop': '正常结束·非任务验收', 'end_turn': '正常结束·非任务验收',
            'stop_sequence': '停止序列', 'tool_calls': '工具调用', 'function_call': '工具调用', 'tool_use': '工具调用',
            'length': '输出额度截断', 'max_tokens': '输出额度截断', 'max_output_tokens': '输出额度截断',
            'content_filter': '内容过滤', 'refusal': '拒答', 'pause_turn': '暂停轮次',
        }.get(reason, '传输完成·语义未知')
    if errors:
        return '异常·' + ','.join(errors)[:24]
    return '旧记录·状态未知'


def decision_text(event):
    if event.get('requestmodel') == stage_policy.MODEL_ID:
        reason = {
            'policy_override': '严重错误或上下文压缩标记，升级',
            'policy_tests_passed': '近期有修改且测试通过，选低成本组',
            'policy_dimensions': '工具信号评分达到阈值',
            'policy_fall_open': '信号不足，选默认组',
            'policy_unavailable': '规则组件不可用',
            'invalid_policy_request': '请求格式无效',
        }.get(event.get('decision_status'), '未记录原因')
        confidence = event.get('policy_confidence')
        score = f'（规则置信度 {confidence:.3f}）' if type(confidence) in (int, float) else ''
        return '本地策略：' + reason + score + '；未调用决策模型'
    probabilities = event.get('probabilities') or {}
    if all(type(probabilities.get(k)) in (int, float) for k in ('efficient', 'capable')):
        threshold = event.get('decision_threshold', 0.1147787322531161)
        if threshold is None:
            return f"顾问判定：无需 {probabilities['efficient']:.2%} / 需要 {probabilities['capable']:.2%}"
        return (f"便宜 {probabilities['efficient']:.2%} / 高级 {probabilities['capable']:.2%}"
                f"；高级≥{threshold:.2%}升级（原始选项概率，非任务成功率）")
    errors = event.get('errors') or []
    if 'model_unavailable_in_lite' in errors:
        return 'Lite 不支持此模式'
    if event.get('requestmodel') == 'switchyard-synergy' and (
            'decision_unavailable' in errors or 'visual_unavailable' in errors):
        return '决策不可用，跳过顾问，优先低成本组'
    if 'visual_unavailable' in errors:
        return '未调用：' + str(event.get('visual_unavailable_reason', '图片原因旧日志未知')) + '，高级组保底'
    if 'decision_unavailable' in errors:
        return '调用/等待失败：无概率，高级组保底'
    return '指定组/模型：不调用决策器' if event.get('requestmodel') != 'switchyard' else '无概率：原因未知'


def usage_cell(attempts):
    """Show measured subtotals; unreported attempts are not free."""
    usages = [usage_of(a) for a in attempts]
    if not usages:
        return '未知'
    def subtotal(key):
        values = [u[key] for u in usages if type(u.get(key)) is int]
        missing = len(usages) - len(values)
        if not values:
            return '未知'
        return str(sum(values)) + (f'+?({missing})' if missing else '')
    paired = [u for u in usages if type(u.get('input_total')) is int and type(u.get('cache_read')) is int]
    total = sum(u['input_total'] for u in paired)
    cache = sum(u['cache_read'] for u in paired)
    ratio = f'{cache / total:.1%}' if total else '未知'
    if paired and len(paired) != len(usages):
        ratio += '(已知)'
    return f"{subtotal('input_total')}/{subtotal('cache_read')}·{ratio}"


def advisor_tokens(info):
    """Measured subtotal; absence of either token component is not zero."""
    values = []
    for attempt in info.get('attempts') or []:
        usage = usage_of(attempt) if isinstance(attempt, dict) else {}
        values.extend(usage[key] for key in ('input_total', 'output_counted')
                      if type(usage.get(key)) is int)
    return sum(values) if values else None


def advisor_token_text(info):
    total = advisor_tokens(info)
    attempts = info.get('attempts') or []
    complete = bool(attempts) and all(
        isinstance(a, dict) and all(type(usage_of(a).get(k)) is int
                                   for k in ('input_total', 'output_counted'))
        for a in attempts)
    return number(total) + ('+?' if total is not None and not complete else '')


def normally_completed(attempt, advisor=False):
    reasons = ('stop', 'end_turn', 'stop_sequence')
    if not advisor:
        reasons += ('tool_calls', 'function_call', 'tool_use')
    return (type(attempt.get('status')) is int and 200 <= attempt['status'] < 300
            and not attempt.get('error') and attempt.get('finish_reason') in reasons)


SKIP_TEXT = {'protocol': '跳过·非Chat', 'hourly_budget': '跳过·每小时次数',
             'spending_budget': '跳过·每小时费用', 'request_spacing': '跳过·未到间隔',
             'advisor_disabled': '跳过·顾问未启用', 'decision_unavailable': '跳过·决策不可用',
             'privacy_disabled': '跳过·脱敏未启用', 'privacy_failed': '跳过·脱敏失败',
             'no_efficient_candidate': '跳过·无低成本候选', 'advisor_ledger_unavailable': '跳过·账本不可用',
             'no_capable_candidate': '跳过·无候选', 'advisor_failed': '失败·照常回答'}


def advisor_cell(event):
    """Advisor outcome: which model answered, and how much it consumed."""
    decision = event.get('consult_decision')
    if decision == 'not_needed':
        return '决策无需'
    if decision == 'not_sampled':
        return '未到抽样'
    if decision == 'not_applicable':
        return '摘要请求'
    info = event.get('advisor')
    if not isinstance(info, dict):
        return '—'
    prefix = '放弃→' if event.get('consult_trigger') == 'executor_gave_up' else ''
    if info.get('used'):
        tokens = advisor_tokens(info)
        return prefix + f"用:{info['used']} " + (f'{advisor_token_text(info)}tok' if tokens is not None else '用量未知')
    return prefix + SKIP_TEXT.get(info.get('skipped'), '跳过')


PRICE_FILE = ROOT / 'reference-prices.json'


def advisor_prices():
    """Use the same exact-model reference rates as the execution report."""
    try:
        return ReferencePrices(json.loads(PRICE_FILE.read_text(encoding='utf-8')))
    except (OSError, ValueError):
        return None


def advisor_cost(attempt, usage, prices):
    """Numeric reference estimate, never a bill or an inferred cache rate."""
    if prices is None:
        return None
    try:
        return prices.cost_attempt({'model_id': attempt.get('reference_price_model'), 'usage': usage})['cost']
    except ValueError:
        return None


def advisor_summary(events):
    """Today's advisor activity: which model answered, spared or skipped, and cost."""
    prices = advisor_prices()
    used = {}
    skipped = {}
    calls = 0
    not_needed = 0
    not_sampled = 0
    for event in events:
        if event.get('consult_decision') == 'not_needed':
            not_needed += 1
            continue
        if event.get('consult_decision') == 'not_sampled':
            not_sampled += 1
            continue
        info = event.get('advisor')
        if not isinstance(info, dict):
            continue
        calls += 1
        if info.get('used'):
            bucket = used.setdefault(info['used'], {'times': 0, 'tokens': 0, 'token_known': False,
                                                   'token_partial': False, 'cost': 0.0, 'known_cost': 0, 'unknown': 0})
            bucket['times'] += 1
            attempts = [a for a in info.get('attempts') or [] if isinstance(a, dict)]
            if not attempts:
                bucket['token_partial'] = True
                bucket['unknown'] += 1
            for attempt in attempts:
                usage = usage_of(attempt)
                tokens = advisor_tokens({'attempts': [attempt]})
                if tokens is not None:
                    bucket['tokens'] += tokens
                    bucket['token_known'] = True
                if any(type(usage.get(k)) is not int for k in ('input_total', 'output_counted')):
                    bucket['token_partial'] = True
                cost = advisor_cost(attempt, usage, prices)
                if cost is None:
                    bucket['unknown'] += 1
                else:
                    bucket['cost'] += cost
                    bucket['known_cost'] += 1
        else:
            key = info.get('skipped') or 'unknown'
            skipped[key] = skipped.get(key, 0) + 1
    lines = [f'顾问调用机会 {calls} 次  采纳建议 {sum(v["times"] for v in used.values())} 次'
             + (f'  决策无需 {not_needed} 次' if not_needed else '')
             + (f'  未到抽样 {not_sampled} 次' if not_sampled else '')]
    attempts = [a for event in events if isinstance(event.get('advisor'), dict)
                for a in event['advisor'].get('attempts') or [] if isinstance(a, dict)]
    if attempts:
        lines.append(f'顾问尝试 {len(attempts)} 次 · 已测 Token {advisor_token_text({"attempts": attempts})}'
                     '（+? 表示仍有未报告用量）')
    for model, data in sorted(used.items(), key=lambda item: -item[1]['times']):
        cost = f'{data["cost"]:.6f} {prices.currency}' if data['known_cost'] else '费用未知'
        tokens = (str(data['tokens']) + ('+?' if data['token_partial'] else '')
                  if data['token_known'] else '未知')
        lines.append(f'  {model}: {data["times"]} 次, {tokens} tok, 参考 {cost}'
                     + (f'（{data["unknown"]} 次费用未知）' if data['unknown'] else ''))
    for reason, count in sorted(skipped.items(), key=lambda item: -item[1]):
        lines.append(f'  {SKIP_TEXT.get(reason, reason)}: {count} 次')
    return '\n'.join(lines)


ADVISOR_HEADER = ('时间', '结果', '顾问', '候选链', '上下文', '建议', '耗时', 'Token', '参考费用')
ADVISOR_WIDTHS = (16, 18, 16, 38, 8, 8, 8, 10, 12)


def clip(text, size):
    text = str(text)
    if width(text) <= size:
        return text
    out = ''
    for char in text:
        if width(out + char) > size - 1:
            break
        out += char
    return out + '…'


def advisor_row(event):
    """One advisor decision, including explicit no-consult decisions."""
    info = event.get('advisor')
    if event.get('consult_decision') in ('not_needed', 'not_applicable', 'not_sampled'):
        return (local_time(event.get('timestamp')), advisor_cell(event), '—', '—', '—', '—', '—', '—', '—')
    if not isinstance(info, dict):
        return None
    prices = advisor_prices()
    attempts = [a for a in info.get('attempts') or [] if isinstance(a, dict)]
    chain = ' → '.join(
        ('✓' if a.get('candidate') == info.get('used') and normally_completed(a, advisor=True) else '✗')
        + str(a.get('candidate', '?')) + ':' + number(a.get('status'))
        for a in attempts) or '—'
    trigger = '·放弃触发' if event.get('consult_trigger') == 'executor_gave_up' else ''
    token_text = advisor_token_text(info)
    costs, unknown_cost = [], False
    for attempt in attempts:
        cost = advisor_cost(attempt, usage_of(attempt), prices)
        if cost is None:
            unknown_cost = True
        else:
            costs.append(cost)
    cost_text = ('未知' if not costs else f'{sum(costs):.6f} {prices.currency}' + ('+?' if unknown_cost else ''))
    result = '用' if info.get('used') else SKIP_TEXT.get(info.get('skipped'), '跳过')
    return (local_time(event.get('timestamp')), result + trigger, info.get('used') or '—', chain,
            number(info.get('context_chars')), number(info.get('advice_chars')),
            seconds(info.get('total_ms')) + 's' if info.get('total_ms') is not None else '未知',
            token_text, cost_text)


def advisor_table(rows, header=True):
    """Fixed-width advisor table; header only for the first batch."""
    lines = []
    if header:
        lines.append('  '.join(pad(name, ADVISOR_WIDTHS[i]) for i, name in enumerate(ADVISOR_HEADER)).rstrip())
        lines.append('  '.join('─' * size for size in ADVISOR_WIDTHS))
    for row in rows:
        lines.append('  '.join(pad(clip(cell, ADVISOR_WIDTHS[i]), ADVISOR_WIDTHS[i])
                               for i, cell in enumerate(row)).rstrip())
    if not rows and header:
        lines.append('最近没有顾问记录')
    return '\n'.join(lines)


TRANSCRIPT = ROOT / '.runtime' / 'synergy-advisor-transcript.jsonl'


def load_transcripts(path):
    """Load only explicitly sanitized v3 exchanges. Never join on request counters."""
    found = {}
    path = Path(path)
    for source_path in (path.with_name(path.name + '.1'), path):
        try:
            info = source_path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 32 * 1024 * 1024:
                continue
            fd = os.open(source_path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
            with os.fdopen(fd, 'rb') as source:
                if not os.path.samestat(info, os.fstat(source.fileno())):
                    continue
                for line in source:
                    if len(line) > 1 << 20:
                        continue
                    try:
                        item = json.loads(line)
                    except (ValueError, RecursionError):
                        continue
                    if (not isinstance(item, dict) or item.get('schema_version') != 3 or
                            item.get('status') != 'completed' or not isinstance(item.get('privacy'), dict) or
                            item['privacy'].get('status') != 'sanitized'):
                        continue
                    decisionid = item.get('decisionid')
                    question = item.get('question_context', item.get('prompt'))
                    answer = item.get('advice')
                    if all(isinstance(value, str) and value for value in (decisionid, question, answer)):
                        found[('decisionid', decisionid)] = (question, answer)
        except OSError:
            continue
    return found


def excerpt(text, full, size=320):
    """Unicode codepoint preview; preserve all original whitespace, even full."""
    text = str(text)
    return text if full or len(text) <= size else text[:size - 1] + '…'


def _qa_for(event, transcripts):
    info = event.get('advisor') or {}
    metadata = info.get('transcript') or {}
    decisionid = event.get('decisionid')
    if (not isinstance(metadata, dict) or metadata.get('status') != 'recorded' or
            not isinstance(decisionid, str) or decisionid != metadata.get('decisionid')):
        return None
    return transcripts.get(('decisionid', decisionid))


def advisor_detail(events, limit=20, header=True, transcripts=None, full=False):
    transcripts = transcripts or {}
    ordered = sorted(events, key=lambda event: str(event.get('timestamp') or ''))
    eligible = [event for event in ordered if isinstance(event.get('advisor'), dict)
                or event.get('consult_decision') in ('not_needed', 'not_applicable', 'not_sampled')]
    picked = eligible[-limit:] if limit else eligible
    lines = []
    if header:
        lines.extend(advisor_table([], header=True).splitlines()[:2])
    for event in picked:
        row = advisor_row(event)
        if not row:
            continue
        lines.append('  '.join(pad(clip(cell, ADVISOR_WIDTHS[i]), ADVISOR_WIDTHS[i])
                               for i, cell in enumerate(row)).rstrip())
        info = event.get('advisor') or {}
        metadata = info.get('transcript') or {}
        status = metadata.get('status') if isinstance(metadata, dict) else metadata
        if status == 'failed':
            lines.append('   问答记录失败')
        elif status == 'disabled':
            lines.append('   未记录问答（未启用）')
        elif info.get('used'):
            qa = _qa_for(event, transcripts)
            if qa:
                # Do not collapse whitespace or indent subsequent lines: full
                # output preserves the original question/answer formatting.
                lines.append('   问：' + excerpt(qa[0], full))
                lines.append('   答：' + excerpt(qa[1], full))
            elif status == 'recorded':
                lines.append('   问答副本不可用')
            else:
                lines.append('   未记录问答（旧记录）')
    if not picked and header:
        lines.append('最近没有顾问记录')
    return '\n'.join(lines)


def cells(event):
    attempts = [a for a in event.get('attempts') or [] if isinstance(a, dict)]
    chain = []
    for attempt in attempts:
        status = attempt.get('status')
        mark = '✓' if normally_completed(attempt) else '✗'
        chain.append(f"{mark}{attempt.get('candidate', '?')}:{number(status)}")
    tier = event.get('tier')
    label = {'efficient': '便宜组', 'capable': '高级组'}.get(tier, str(tier or '未知'))
    if event.get('cross_tier_fallback'):
        label += '→跨组'
    successful = attempts[-1] if attempts and event.get('transport_succeeded') is True and not attempts[-1].get('error') else None
    served = successful.get('candidate', '—') if successful else '—'
    probabilities = event.get('probabilities') or {}
    probs = f"{probabilities['efficient']:.1%}/{probabilities['capable']:.1%}" if all(type(probabilities.get(k)) in (int,float) for k in ('efficient','capable')) else '—'
    status = event.get('decision_status', '旧')
    reason = successful.get('finish_reason', '未知') if successful else 'error' if event.get('errors') else '未知'
    short_model = event.get('decision_model') or '未记录'
    if event.get('decision_called') is False or status in ('visual_bypass','not_applicable','queue_timeout'):
        short_model = '未调用'
    if event.get('requestmodel') == stage_policy.MODEL_ID:
        short_model = '本地规则'
    sampled = event.get('decision_image_count', (event.get('input_shape') or {}).get('decision_images', '?'))
    images = f"{sampled}/{event.get('image_count', '?')}"
    return [local_time(event.get('timestamp')), str(event.get('requestmodel') or '?'), short_model, label,
            probs, images, f'{served}', advisor_cell(event), ' → '.join(chain) or '—',
            seconds(event.get('routing_latency_ms')), seconds(event.get('total_latency_ms')),
            usage_cell([successful]) if successful else '未知', f'{status}/{reason}']


HEADER = ['时间', '入口', '决策模型', '选组', '概率E/C', '图取/总', '响应模型', '顾问', '尝试链', '路由s', '总s', '输入/缓存(响应)', '状态/结束']


def table(rows, header=True, sizes=None):
    """Render rows as an aligned table. Follow mode keeps one header and widths."""
    if not rows and sizes is None:
        return '还没有决策记录。', None
    sizes = [width(name) for name in HEADER] if sizes is None else list(sizes)
    for row in rows:
        for index, cell in enumerate(row):
            sizes[index] = max(sizes[index], width(str(cell)))
    out = []
    if header:
        out.append('  '.join(pad(HEADER[i], sizes[i]) for i in range(len(HEADER))))
        out.append('  '.join('─' * sizes[i] for i in range(len(HEADER))))
    for row in rows:
        out.append('  '.join(pad(str(cell), sizes[i]) for i, cell in enumerate(row)))
    return '\n'.join(out), sizes


def detail(event):
    lines = [f"请求 {event.get('decisionid', '?')}  入口 {event.get('requestmodel', '?')}  状态 {state_of(event)}"]
    if event.get('request_kind') == 'compaction':
        lines.append(f"  压缩 · {event.get('delivery_mode', '?')} · 预算 {seconds(event.get('timeout_budget_ms'))} s")
    decision_model = event.get('decision_model') or ('未调用' if event.get('decision_called') is False else '旧记录未知')
    lines.append(f"  决策模型 {decision_model}  图片 {event.get('decision_image_count', '?')}/{event.get('image_count', '?')}  未看 {event.get('unseen_image_count', '?')}")
    lines.append(f"  决策组 {event.get('tier', '?')} · {decision_text(event)} · 跨组兜底 {event.get('cross_tier_fallback', '旧记录未记录')}")
    lines.append(f"  选组总耗时 {seconds(event.get('routing_latency_ms'))} s  排队 {seconds(event.get('decision_queue_ms'))} s  "
                 f"决策调用 {seconds(event.get('decision_call_ms'))} s  状态 {event.get('decision_status', '旧记录未知')}  "
                 f"请求总耗时 {seconds(event.get('total_latency_ms'))} s")
    for index, attempt in enumerate(event.get('attempts') or [], 1):
        if not isinstance(attempt, dict):
            continue
        usage = usage_of(attempt)
        total, read = usage.get('input_total'), usage.get('cache_read')
        ratio = f'{read / total:.1%}' if type(total) is int and total and type(read) is int else '未知'
        lines.append(f"  {index}. {attempt.get('candidate', '?')} / {attempt.get('model', '?')} "
                     f"[{attempt.get('channel', '?')}] HTTP={number(attempt.get('status'))} "
                     f"{seconds(attempt.get('latency_ms'))} s  结束原因={attempt.get('finish_reason', '旧记录未知')}"
                     + (f"  错误={attempt['error']}" if attempt.get('error') else ''))
        lines.append(f"     输入 {number(total)}  输出 {number(usage.get('output_counted'))}  "
                     f"缓存读 {number(read)}  缓存写 {number(usage.get('cache_write'))}  命中率 {ratio}")
    if event.get('consult_verdict'):
        lines.append(f"  协同模式：决策器建议 {event['consult_verdict']}，优先低成本组执行")
    info = event.get('advisor')
    if isinstance(info, dict):
        if info.get('used'):
            lines.append(f"  顾问 {info['used']} · 上下文 {number(info.get('context_chars'))} 字符 · "
                         f"建议 {number(info.get('advice_chars'))} 字符 · 往返 {seconds(info.get('total_ms'))} s")
        else:
            lines.append('  顾问未采纳：' + str(info.get('skipped', '未知')))
        prices = advisor_prices()
        for index, attempt in enumerate(info.get('attempts') or [], 1):
            if not isinstance(attempt, dict):
                continue
            usage = usage_of(attempt)
            cost = advisor_cost(attempt, usage, prices)
            lines.append(f"    顾问{index}. {attempt.get('candidate', '?')} HTTP={number(attempt.get('status'))} "
                         f"{seconds(attempt.get('latency_ms'))} s  输入 {number(usage.get('input_total'))} "
                         f"缓存读 {number(usage.get('cache_read'))} 输出 {number(usage.get('output_counted'))}"
                         + (f"  参考费用 {cost:.6f} {prices.currency}" if cost is not None else '')
                         + (f"  错误={attempt['error']}" if attempt.get('error') else ''))
    if event.get('errors'):
        lines.append('  事件：' + ', '.join(str(e) for e in event['errors']))
    return '\n'.join(lines)


def read_events(path, limit):
    records = []
    if not path.is_file():
        return records
    with path.open(encoding='utf-8', errors='replace') as source:
        for line in source:
            if len(line) > 1 << 20:
                continue
            try:
                value = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if isinstance(value, dict) and isinstance(value.get('attempts'), list):
                records.append(value)
    return records[-limit:] if limit else records


def select(events, args):
    if args.model:
        events = [e for e in events if e.get('requestmodel') == args.model]
    if args.errors:
        events = [e for e in events if e.get('errors') or len(e.get('attempts') or []) > 1]
    return events


def emit(events, args, header=True, sizes=None):
    """Print selected events; returns column widths so follow mode never repeats headers."""
    events = select(events, args)
    if not events:
        return sizes
    if args.raw:
        for event in events:
            print(json.dumps(event, ensure_ascii=False, allow_nan=False), flush=True)
        return sizes
    text, sizes = table([cells(event) for event in events], header, sizes)
    print(text, flush=True)
    if args.detail:
        for event in events:
            print('\n' + detail(event), flush=True)
    return sizes


class LogCursor:
    """Byte offsets, partial UTF-8 lines and rotation handled without lost events."""
    def __init__(self, path):
        self.path = path
        self.position = 0
        self.identity = None
        self.pending = b''
        self.discarding = False

    def read_new(self):
        events = []
        try:
            with self.path.open('rb') as source:
                info = os.fstat(source.fileno())
                identity = (info.st_dev, info.st_ino)
                if identity != self.identity or info.st_size < self.position:
                    self.position = 0
                    self.pending = b''
                    self.discarding = False
                self.identity = identity
                source.seek(self.position)
                # Bound each read, including malformed/oversized log records.
                while chunk := source.read(65536):
                    self.position = source.tell()
                    lines = (self.pending + chunk).split(b'\n')
                    self.pending = lines.pop()
                    for line in lines:
                        if self.discarding:
                            self.discarding = False
                            continue
                        if len(line) > 1 << 20:
                            continue
                        try:
                            value = json.loads(line)
                        except (ValueError, RecursionError):
                            continue
                        if isinstance(value, dict) and isinstance(value.get('attempts'), list):
                            events.append(value)
                    if len(self.pending) > 1 << 20:
                        self.pending = b''
                        self.discarding = True
        except FileNotFoundError:
            pass
        return events


def follow(cursor, args, sizes):
    """Append new rows under the single header printed by the caller."""
    while True:
        time.sleep(1)
        events = cursor.read_new()
        if events:
            sizes = emit(events, args, header=sizes is None, sizes=sizes)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('-n', '--recent', type=int, default=10)
    parser.add_argument('-f', '--follow', action='store_true')
    parser.add_argument('--errors', action='store_true')
    parser.add_argument('--detail', action='store_true')
    parser.add_argument('--raw', action='store_true')
    parser.add_argument('--model')
    parser.add_argument('--advisor', action='store_true', help='顾问调用与消耗汇总')
    parser.add_argument('--advisor-detail', action='store_true', help='逐次顾问调用明细')
    parser.add_argument('--advisor-transcript', type=Path, default=TRANSCRIPT, help='顾问问答副本（本地）')
    parser.add_argument('--full', action='store_true', help='显示完整问答，不截断')
    parser.add_argument('--log', type=Path, default=DEFAULT_LOG)
    args = parser.parse_args(argv)
    if not 0 <= args.recent <= 10000:
        parser.error('recent must be 0..10000')
    path = args.log if args.log.is_absolute() else ROOT / args.log
    if not path.is_file():
        print('还没有决策记录。', file=sys.stderr)
        return 1
    if args.advisor or args.advisor_detail:
        events = read_events(path, None)
        today = datetime.now(STAMP).strftime('%Y-%m-%d')
        picked = []
        for event in events:
            stamp = event.get('timestamp')
            try:
                if datetime.fromisoformat(stamp).astimezone(STAMP).strftime('%Y-%m-%d') != today:
                    continue
            except (TypeError, ValueError):
                continue
            picked.append(event)
        if args.advisor_detail and args.follow:
            cursor = LogCursor(path)
            initial = cursor.read_new()
            print(advisor_detail(initial, args.recent or 20,
                                 transcripts=load_transcripts(args.advisor_transcript), full=args.full))
            try:
                while True:
                    time.sleep(1)
                    fresh = cursor.read_new()
                    if fresh:
                        text = advisor_detail(fresh, 10_000, header=False,
                                              transcripts=load_transcripts(args.advisor_transcript), full=args.full)
                        if text:
                            print(text, flush=True)
            except KeyboardInterrupt:
                return 0
        if args.advisor_detail:
            print(advisor_detail(picked, args.recent or 20,
                                 transcripts=load_transcripts(args.advisor_transcript), full=args.full))
        else:
            print(advisor_summary(picked))
        return 0
    try:
        if args.follow:
            cursor = LogCursor(path)
            events = cursor.read_new()
            sizes = emit(events[-args.recent:] if args.recent else events, args)
            follow(cursor, args, sizes)
        else:
            emit(read_events(path, args.recent or None), args)
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
