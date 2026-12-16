#!/usr/bin/env python3
"""Offline read-only log viewer tests. No runtime or model calls."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from probability_router.route_log import (LogCursor, state_of, decision_text, table, HEADER, cells, usage_cell,
                                          detail, advisor_detail, load_transcripts)
from probability_router.dashboard import render


def line(name):
    return json.dumps({'requestmodel': name, 'attempts': []}, ensure_ascii=False).encode() + b'\n'


def exchange(**fields):
    return json.dumps({'schema_version': 3, 'status': 'completed', 'privacy': {'status': 'sanitized'},
                       **fields}, ensure_ascii=False) + '\n'


def recorded(decisionid):
    return {'status': 'recorded', 'decisionid': decisionid}


class RouteLog(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'log.jsonl'
        self.path.write_bytes(b'')
        self.cursor = LogCursor(self.path)

    def test_partial_json_utf8_and_no_duplicate_reads(self):
        data = line('低成本组')
        index = data.index('低'.encode()) + 1
        self.path.write_bytes(data[:index])
        self.assertEqual(self.cursor.read_new(), [])
        with self.path.open('ab') as f:
            f.write(data[index:])
        self.assertEqual(self.cursor.read_new()[0]['requestmodel'], '低成本组')
        self.assertEqual(self.cursor.read_new(), [])

    def test_rotation_and_truncation(self):
        self.path.write_bytes(line('before' * 30))
        self.assertEqual(len(self.cursor.read_new()), 1)
        self.path.write_bytes(line('short'))
        self.assertEqual(self.cursor.read_new()[0]['requestmodel'], 'short')
        replacement = self.path.with_name('replacement')
        replacement.write_bytes(line('rotated' * 30))
        # Verify both resolved paths before replacing this temporary test file.
        self.assertEqual(replacement.parent.resolve(), Path(self.temp.name).resolve())
        self.assertEqual(self.path.parent.resolve(), Path(self.temp.name).resolve())
        replacement.replace(self.path)
        self.assertEqual(self.cursor.read_new()[0]['requestmodel'], 'rotated' * 30)

    def test_missing_file_does_not_advance(self):
        cursor = LogCursor(self.path.with_name('missing'))
        self.assertEqual(cursor.read_new(), [])
        self.assertEqual(cursor.position, 0)

    def test_oversized_invalid_lines_do_not_hide_next_record(self):
        self.path.write_bytes(b'x' * ((1 << 20) + 100))
        self.assertEqual(self.cursor.read_new(), [])
        with self.path.open('ab') as f:
            f.write(b'x\nnot json\n' + line('next'))
        self.assertEqual(self.cursor.read_new()[0]['requestmodel'], 'next')

    def test_header_printed_once_across_batches(self):
        rows = [cells({'requestmodel':'switchyard','attempts':[]})]
        first, sizes = table(rows, header=True)
        self.assertIn(HEADER[0], first)
        self.assertIn('─', first)
        second, sizes = table(rows, header=False, sizes=sizes)
        self.assertNotIn(HEADER[3], second)
        self.assertNotIn('─', second)
        self.assertEqual(second.count('\n'), 0)
        wide = rows[0].copy()
        wide[3] = '高级组' * 30
        wider, _ = table([wide], header=False, sizes=sizes)
        self.assertGreater(len(wider), len(second))

    def test_successful_model_usage_not_hidden_by_failed_attempt(self):
        failed={'candidate':'a','status':429,'error':'candidate_unavailable','usage':None}
        ok={'candidate':'b','status':200,'finish_reason':'stop','usage':{'prompt_tokens':100,'completion_tokens':10,'prompt_tokens_details':{'cached_tokens':80}}}
        event={'requestmodel':'switchyard','transport_succeeded':True,'attempts':[failed,ok],'decision_model':'local-choice','image_count':5,'decision_image_count':2}
        row=cells(event)
        self.assertEqual(row[2],'local-choice')
        self.assertEqual(row[5],'2/5')
        self.assertEqual(row[6],'b')
        self.assertEqual(row[7],'—')          # advisor column: not a synergy request
        self.assertEqual(row[11],'100/80·80.0%')
        self.assertIn('+?(1)',usage_cell([failed,ok]))
        event['transport_succeeded']=False
        self.assertEqual(cells(event)[11],'未知')

    def test_bypassed_model_is_not_mislabeled_old_or_unknown(self):
        row=cells({'requestmodel':'switchyard','decision_status':'visual_bypass','image_count':3,'input_shape':{'decision_images':0},'attempts':[]})
        self.assertEqual(row[2],'未调用')
        self.assertEqual(row[5],'0/3')
        self.assertEqual(cells({'attempts':[]})[2],'未记录')

    def test_policy_logs_and_synergy_do_not_imply_decision_thresholds(self):
        policy = {'requestmodel': 'switchyard-policy', 'tier': 'efficient', 'decision_called': False,
                  'decision_model': None, 'decision_status': 'policy_fall_open', 'policy_confidence': .462117,
                  'attempts': [], 'probabilities': None}
        self.assertEqual(cells(policy)[2], '本地规则')
        self.assertIn('信号不足', detail(policy))
        self.assertNotIn('决策模型 None', detail(policy))
        synergy = {'requestmodel': 'switchyard-synergy', 'decision_threshold': None, 'attempts': [],
                   'probabilities': {'efficient': .6, 'capable': .4}}
        html = render([policy, synergy, {'requestmodel':'switchyard','tier':'capable','attempts':[]}])
        self.assertIn('策略路由 · efficient', html)
        self.assertIn('决策路由 · capable', html)
        self.assertIn('顾问判定', html)
        self.assertNotIn('11.48%', html)

    def test_failed_synergy_decisions_never_claim_a_full_context_upgrade(self):
        event = {'requestmodel': 'switchyard-synergy', 'attempts': [], 'tier': 'efficient',
                 'errors': ['decision_unavailable'], 'advisor': {'skipped': 'decision_unavailable'}}
        self.assertIn('跳过顾问', decision_text(event))
        self.assertNotIn('高级组保底', detail(event))
        self.assertIn('决策不可用', cells(event)[7])
        self.assertIn('Lite', decision_text({'errors': ['model_unavailable_in_lite']}))

    def test_advisor_cost_uses_exact_public_price_and_complete_usage(self):
        from probability_router.route_log import advisor_cost, usage_of
        from probability_router.pricing import ReferencePrices
        rates = ReferencePrices({'schema_version': 1, 'prices': [{
            'model_id': 'sample', 'currency': 'USD', 'source_url': 'https://example.invalid/pricing',
            'as_of': '2026-01-01', 'input_per_million': 2, 'output_per_million': 8,
            'cache_read_per_million': .5}]})
        attempt = {'reference_price_model': 'sample', 'model': 'not-a-reference-id',
                   'usage': {'prompt_tokens': 100, 'completion_tokens': 10,
                             'prompt_tokens_details': {'cached_tokens': 40}}}
        self.assertAlmostEqual(advisor_cost(attempt, usage_of(attempt), rates), .00022)
        self.assertIsNone(advisor_cost({'model': 'sample'}, usage_of(attempt), rates))
        del attempt['usage']['prompt_tokens_details']
        self.assertIsNone(advisor_cost(attempt, usage_of(attempt), rates))

    def test_completion_is_not_task_acceptance(self):
        event = {'transport_succeeded': True, 'attempts': [{'finish_reason': 'stop'}]}
        self.assertEqual(state_of(event), '正常结束·非任务验收')
        event['attempts'][0]['finish_reason'] = 'length'
        self.assertEqual(state_of(event), '输出额度截断')
        event['attempts'][0]['finish_reason'] = 'tool_calls'
        self.assertEqual(state_of(event), '工具调用')

    def test_probability_and_dashboard_escaping(self):
        event = {'requestmodel': '<script>x</script>', 'tier': 'capable', 'probabilities': {'efficient': .8, 'capable': .2}, 'attempts': []}
        self.assertIn('80.00%', decision_text(event))
        self.assertIn('20.00%', decision_text(event))
        self.assertIn('11.48%', decision_text(event))
        html = render([event])
        self.assertNotIn('<script>x</script>', html)
        self.assertIn('&lt;script&gt;', html)


    def test_synergy_advisor_column_and_detail(self):
        event={'requestmodel':'switchyard-synergy','tier':'efficient','transport_succeeded':True,'consult_verdict':'capable',
               'decision_model':'local-choice',
               'attempts':[{'candidate':'efficient-a','status':200,'finish_reason':'stop',
                            'usage':{'prompt_tokens':100,'completion_tokens':10}}],
               'advisor':{'requested':True,'used':'capable-a','context_chars':12000,'advice_chars':300,
                          'total_ms':4000,'attempts':[{'candidate':'capable-a','status':200,
                          'latency_ms':3900,'usage':{'input_tokens':3000,'cache_read_input_tokens':8000,'output_tokens':200}}]}}
        row=cells(event)
        self.assertEqual(row[1],'switchyard-synergy')
        self.assertEqual(row[3],'便宜组')
        self.assertEqual(row[6],'efficient-a')
        self.assertEqual(row[7],'用:capable-a 11200tok')
        text=detail(event)
        self.assertIn('协同模式：决策器建议 capable',text)
        self.assertIn('顾问 capable-a',text)
        self.assertIn('4.00 s',text)
        skipped={'requestmodel':'switchyard-synergy','transport_succeeded':True,'attempts':[],
                 'advisor':{'requested':True,'skipped':'hourly_budget'}}
        self.assertEqual(cells(skipped)[7],'跳过·每小时次数')
        self.assertIn('顾问未采纳：hourly_budget',detail(skipped))
        self.assertEqual(cells({'attempts':[]})[7],'—')


    def test_advisor_decision_without_call_is_explicit(self):
        event = {'requestmodel': 'switchyard-synergy', 'tier': 'efficient',
                 'consult_verdict': 'efficient', 'consult_decision': 'not_needed', 'attempts': []}
        self.assertEqual(cells(event)[7], '决策无需')
        from probability_router.route_log import advisor_summary
        self.assertIn('决策无需 1 次', advisor_summary([event]))

    def test_advisor_detail_rows_sorted_and_partial_marks(self):
        def ev(ts, **info):
            return {'timestamp': ts, 'requestmodel': 'switchyard-synergy', 'consult_verdict': 'capable',
                    'attempts': [], 'advisor': {'requested': True, **info}}
        failed = {'candidate': 'capable-a', 'status': 503, 'usage': None}
        ok = {'candidate': 'capable-b', 'status': 200, 'finish_reason': 'stop',
              'usage': {'prompt_tokens': 100, 'completion_tokens': 10,
                        'prompt_tokens_details': {'cached_tokens': 60, 'cache_creation_tokens': 20}}}
        events = [ev('2026-10-29T10:46:20+00:00', skipped='request_spacing'),
                  ev('2026-10-29T10:44:29+00:00', used='capable-b', context_chars=60192, advice_chars=704,
                     total_ms=16760, attempts=[failed, ok])]
        text = advisor_detail(events, 5)
        self.assertIn('时间', text)
        self.assertIn('✓capable-b:200', text)
        self.assertIn('✗capable-a:503', text)
        self.assertIn('60192', text)
        self.assertIn('110+', text)  # known tokens across attempts, "+" marks unknown attempt
        self.assertLess(text.index('18:44:29'), text.index('18:46:20'))
        self.assertNotIn('时间', advisor_detail(events, 5, header=False))
        self.assertIn('最近没有顾问记录', advisor_detail([], 5))


    def test_advisor_transcript_shows_question_and_answer(self):
        import tempfile
        from pathlib import Path as P
        event = {'timestamp': '2026-10-29T10:44:29+00:00', 'requestmodel': 'switchyard-synergy',
                  'synergy_request_no': 42, 'decisionid': 'example', 'attempts': [],
                  'advisor': {'requested': True, 'used': 'capable-b', 'context_chars': 100,
                              'transcript': recorded('example'),
                             'advice_chars': 20, 'total_ms': 1000,
                              'attempts': [{'candidate': 'capable-b', 'status': 200, 'usage': None}]}}
        with tempfile.TemporaryDirectory() as d:
            path = P(d) / 'transcript.jsonl'
            long_q = '问' * 400
            path.write_text(exchange(decisionid='example', request_no=42, prompt=long_q, advice='先拆页面状态'))
            text = advisor_detail([event], 5, transcripts=load_transcripts(path))
            self.assertIn('问：', text)
            self.assertIn('答：先拆页面状态', text)
            self.assertIn('…', text)  # long excerpt truncated by default
            full = advisor_detail([event], 5, transcripts=load_transcripts(path), full=True)
            self.assertNotIn('…', full.split('问：', 1)[1])


    def test_rotated_v3_only_requires_sanitization_and_exact_decisionid(self):
        rotated = self.path.with_name(self.path.name + '.1')
        rotated.write_text(exchange(request_no=7, prompt='legacy question', advice='legacy answer')
                           + exchange(decisionid='stable', request_no=8, prompt='stable question', advice='stable answer')
                           + 'not json\n[]\n')
        self.path.write_text(exchange(decisionid='other', request_no=8, prompt='wrong reused counter', advice='wrong')
                             + exchange(decisionid='stable', schema_version=2, prompt='original', advice='old')
                             + exchange(decisionid='stable', privacy={'status': 'disabled'}, prompt='original', advice='bad')
                             + exchange(decisionid='stable', status='failed', prompt='failed', advice='failed')
                             + exchange(decisionid='new-only', question_context='context field', advice='new answer'))
        transcripts = load_transcripts(self.path)
        self.assertNotIn('7', transcripts)
        def event(**fields):
            return {'attempts': [], 'advisor': {'used': 'synthetic', 'transcript': recorded(fields.get('decisionid'))}, **fields}
        text = advisor_detail([event(synergy_request_no=7), event(decisionid='stable', synergy_request_no=8),
                               event(decisionid='new-only')], transcripts=transcripts)
        self.assertNotIn('legacy', text)
        self.assertNotIn('original', text)
        self.assertIn('问：stable question', text)
        self.assertIn('问：context field', text)
        self.assertNotIn('wrong reused counter', text)
        missing = event(decisionid='absent', synergy_request_no=8)
        self.assertIn('问答副本不可用', advisor_detail([missing], transcripts=transcripts))
        self.assertNotIn('问：', advisor_detail([missing], transcripts=transcripts))
        evicted = event(decisionid='evicted', synergy_request_no=7)
        self.assertIn('问答副本不可用', advisor_detail([evicted], transcripts=transcripts))
        self.assertNotIn('问：', advisor_detail([evicted], transcripts=transcripts))
        # Missing active file must not hide rotated historical Q/A.
        self.assertEqual(load_transcripts(self.path.with_name('missing')), {})
        rotated_only = self.path.with_name('only.jsonl')
        rotated_only.with_name(rotated_only.name + '.1').write_text(exchange(decisionid='rotate', prompt='rotated only', advice='ok'))
        self.assertEqual(load_transcripts(rotated_only)[('decisionid', 'rotate')], ('rotated only', 'ok'))

    def test_preview_unicode_limit_and_full_original_formatting(self):
        from probability_router.route_log import excerpt
        question = '  first\n\n\tsecond  \r\n' + '问🙂' * 200 + '\n  tail '
        answer = '\n  answer\n\n\tindent\r\n trailing  '
        event = {'decisionid': 'format', 'attempts': [], 'advisor': {'used': 'synthetic', 'transcript': recorded('format')}}
        transcripts = {('decisionid', 'format'): (question, answer)}
        preview = advisor_detail([event], transcripts=transcripts)
        self.assertEqual(len(excerpt(question, False)), 320)
        self.assertEqual(excerpt(question, False), question[:319] + '…')
        self.assertIn('问：  first\n\n\tsecond  \r\n', preview)
        self.assertIn('答：' + answer, preview)
        full = advisor_detail([event], transcripts=transcripts, full=True)
        self.assertIn('问：' + question + '\n   答：' + answer, full)
        self.assertEqual(excerpt(question, True), question)

    def test_transcript_missing_old_failed_and_disabled_are_distinct(self):
        def event(metadata=None):
            info = {'used': 'synthetic'}
            if metadata is not None:
                info['transcript'] = metadata
            return {'decisionid': 'x', 'attempts': [], 'advisor': info}
        self.assertIn('未记录问答（旧记录）', advisor_detail([event()]))
        failed = advisor_detail([event({'status': 'failed', 'error': 'transcript_io_failed'})],
                                transcripts={('decisionid', 'x'): ('synthetic q', 'synthetic a')})
        self.assertIn('问答记录失败', failed)
        self.assertNotIn('问：', failed)
        disabled = advisor_detail([event({'status': 'disabled'})],
                                  transcripts={('decisionid', 'x'): ('synthetic q', 'synthetic a')})
        self.assertIn('未记录问答（未启用）', disabled)
        self.assertNotIn('synthetic q', disabled)
        self.assertIn('问答副本不可用', advisor_detail([event({'status': 'recorded'})]))

    def test_advisor_detail_decision_rows_and_follow_batch_header(self):
        events = [{'timestamp': '2026-10-29T11:00:00+00:00', 'consult_decision': 'not_needed', 'attempts': []},
                  {'timestamp': '2026-10-29T11:01:00+00:00', 'consult_decision': 'not_applicable', 'attempts': []}]
        self.assertIn('决策无需', advisor_detail(events))
        self.assertIn('摘要请求', advisor_detail(events))
        fresh = advisor_detail(events, header=False)
        self.assertIn('决策无需', fresh)
        self.assertNotIn('时间', fresh)
        self.assertNotIn('最近没有顾问记录', fresh)

    def test_partial_usage_keeps_output_and_missing_component_marker(self):
        from probability_router.route_log import advisor_tokens, advisor_cell, advisor_summary, usage_of
        output_only = {'candidate': 'synthetic', 'status': 200, 'finish_reason': 'stop',
                       'usage': {'completion_tokens': 17}}
        input_only = {'candidate': 'synthetic', 'status': 200, 'finish_reason': 'stop',
                      'usage': {'prompt_tokens': 100}}
        self.assertEqual(usage_of(output_only)['output_counted'], 17)
        for attempts, total in (([output_only], 17), ([input_only], 100), ([input_only, output_only], 117)):
            event = {'attempts': [], 'advisor': {'used': 'synthetic', 'attempts': attempts}}
            self.assertEqual(advisor_tokens(event['advisor']), total)
            self.assertIn(f'{total}+?tok', advisor_cell(event))
            self.assertIn(f'{total}+?', advisor_detail([event]))
            self.assertIn(f'{total}+? tok', advisor_summary([event]))
        info = {'used': 'synthetic', 'attempts': [{'usage': None}]}
        self.assertIn('未知 tok', advisor_summary([{'advisor': info}]))
        self.assertIn('输出 17', detail({'attempts': [output_only]}))
        from probability_router.route_log import advisor_row
        failed = {'attempts': [], 'advisor': {'skipped': 'advisor_failed', 'attempts': [output_only]}}
        self.assertEqual(advisor_row(failed)[7], '17+?')
        self.assertIn('已测 Token 17+?', advisor_summary([failed]))
        self.assertNotIn('✓synthetic:200', advisor_detail([failed]))

    def test_only_used_normal_complete_advisor_attempt_gets_success_mark(self):
        from probability_router.route_log import advisor_row
        for reason, error, used, success in [('stop', None, 'synthetic', True),
                                             ('length', None, 'synthetic', False),
                                             ('stop', 'advisor_incomplete', 'synthetic', False),
                                             (None, None, 'synthetic', False),
                                             ('stop', None, 'another', False),
                                             ('content_filter', None, 'synthetic', False)]:
            attempt = {'candidate': 'synthetic', 'status': 200, 'finish_reason': reason, 'error': error}
            row = advisor_row({'advisor': {'used': used, 'attempts': [attempt]}})
            self.assertIn(('✓' if success else '✗') + 'synthetic:200', row[3])
        incomplete = {'status': 200, 'candidate': 'synthetic', 'finish_reason': 'stop', 'error': 'stream_interrupted'}
        event = {'attempts': [incomplete], 'transport_succeeded': True}
        self.assertIn('✗synthetic:200', cells(event)[8])
        self.assertTrue(state_of(event).startswith('异常'))


    def test_cli_follow_defaults_to_preview_and_full_is_explicit(self):
        from contextlib import redirect_stdout
        import io
        from unittest.mock import patch
        from probability_router.route_log import main
        event = {'decisionid': 'cli-test', 'synergy_request_no': 55, 'attempts': [],
                 'advisor': {'used': 'synthetic', 'transcript': recorded('cli-test')}}
        self.path.write_text(json.dumps(event) + '\n')
        transcript = self.path.with_name('transcript.jsonl')
        question = 'synthetic\n  question ' + '问' * 400
        transcript.write_text(exchange(decisionid='cli-test', request_no=55,
                                       prompt=question, advice='synthetic answer'))
        args = ['--advisor-detail', '--follow', '--log', str(self.path), '--advisor-transcript', str(transcript)]
        for flags, full in (([], False), (['--full'], True)):
            output = io.StringIO()
            with redirect_stdout(output), patch('probability_router.route_log.time.sleep', side_effect=KeyboardInterrupt):
                self.assertEqual(main(args + flags), 0)
            text = output.getvalue()
            self.assertIn('问：synthetic\n  question ', text)
            self.assertEqual(question in text, full)
            self.assertEqual('…' in text, not full)
            self.assertIn('答：synthetic answer', text)

    def test_shell_advisor_detail_argument_combinations_are_temp_only(self):
        import shutil
        import subprocess
        root = Path(self.temp.name) / 'project'
        (root / 'bin').mkdir(parents=True)
        interpreter = root / 'bin/python3'
        interpreter.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
        interpreter.chmod(0o700)
        wrapper = root / 'bin/route-log.sh'
        shutil.copyfile(Path(__file__).resolve().parents[1] / 'bin/route-log.sh', wrapper)
        env = {'PATH': f'{root / "bin"}:/bin:/usr/bin'}
        stats = subprocess.run(['bash', str(wrapper), 'stats'], env=env, capture_output=True, text=True, check=True)
        self.assertEqual(stats.stdout.splitlines(), ['-m', 'probability_router.production_stats'])
        for args, recent, follow, full in (([], '20', False, False),
                                            (['follow'], '20', True, False),
                                            (['follow', 'full'], '20', True, True),
                                            (['full'], '20', False, True),
                                            (['5', 'full'], '5', False, True)):
            result = subprocess.run(['bash', str(wrapper), 'advisor-detail', *args], env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            argv = result.stdout.splitlines()
            self.assertEqual(argv[argv.index('--recent') + 1], recent)
            self.assertEqual('--follow' in argv, follow)
            self.assertEqual('--full' in argv, full)


if __name__ == '__main__':
    unittest.main(verbosity=2)
