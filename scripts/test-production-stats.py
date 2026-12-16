#!/usr/bin/env python3
import json,sys,unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from probability_router.production_stats import normalized,summarize
ROOT=Path(__file__).resolve().parents[1]

class ProductionStats(unittest.TestCase):
 def test_policy_time_is_not_decision_model_time(self):
  table=json.loads((ROOT/'reference-prices.json').read_text())
  records=[{'requestmodel':'switchyard-policy','decision_status':'policy_fall_open','tier':'efficient','routing_latency_ms':4,'attempts':[]},
           {'requestmodel':'switchyard','decision_status':'model_choice','tier':'capable','routing_latency_ms':900,'attempts':[]}]
  result=summarize(records,table)
  self.assertEqual(result['automatic_requests'],1);self.assertEqual(result['policy_requests'],1)
  self.assertEqual(result['mean_automatic_routing_ms'],900);self.assertEqual(result['mean_policy_routing_ms'],4)
 def test_chat_cache_and_reasoning_not_doublecounted(self):
  u=normalized({'prompt_tokens':100,'completion_tokens':30,'prompt_tokens_details':{'cached_tokens':40},'completion_tokens_details':{'reasoning_tokens':20}})
  self.assertEqual(u['input_total'],100);self.assertEqual(u['cache_read'],40);self.assertEqual(u['output_counted'],30)
 def test_anthropic_disjoint_input_and_ttl(self):
  u=normalized({'input_tokens':100,'output_tokens':30,'cache_read_input_tokens':200,'cache_creation_input_tokens':50,'cache_creation':{'ephemeral_5m_input_tokens':50}})
  self.assertEqual(u['input_total'],350);self.assertEqual(u['cache_write_ttl_seconds'],300)
 def test_missing_cache_is_unknown(self):
  table=json.loads((ROOT/'reference-prices.json').read_text())
  result=summarize([{'requestmodel':'switchyard','routing_latency_ms':50,'decision_status':'model_choice','attempts':[{'candidate':'one','reference_price_model':'sample','usage':{'prompt_tokens':100,'completion_tokens':10}}]}],table)
  group=result['by_candidate']['one'];self.assertIsNone(group['total_cost_usd']);self.assertEqual(group['known_cost_attempts'],0)
  self.assertEqual(result['mean_automatic_routing_ms'],50)
 def test_retries_all_counted_and_forced_route_not_in_auto_latency(self):
  table=json.loads((ROOT/'reference-prices.json').read_text())
  attempt={'candidate':'one','reference_price_model':'deepseek-flash','usage':{'prompt_tokens':100,'completion_tokens':10,'prompt_tokens_details':{'cached_tokens':0}}}
  records=[{'requestmodel':'switchyard-efficient','routing_latency_ms':0,'attempts':[attempt,attempt],'errors':[],'transport_succeeded':True}]
  result=summarize(records,table);self.assertEqual(result['by_candidate']['one']['attempts'],2)
  self.assertEqual(result['fallback_transport_rescues'],1);self.assertIsNone(result['mean_automatic_routing_ms'])
 def test_all_attempts_failed_is_not_a_rescue(self):
  table=json.loads((ROOT/'reference-prices.json').read_text())
  attempt={'candidate':'one','reference_price_model':'deepseek-flash','usage':{'prompt_tokens':100,'completion_tokens':10,'prompt_tokens_details':{'cached_tokens':0}}}
  records=[{'requestmodel':'switchyard','routing_latency_ms':10,'attempts':[attempt,attempt],'errors':['candidate_pool_exhausted'],'transport_succeeded':False}]
  result=summarize(records,table);self.assertEqual(result['fallback_transport_rescues'],0)
 def test_single_attempt_stream_success_is_not_a_rescue(self):
  table=json.loads((ROOT/'reference-prices.json').read_text())
  attempt={'candidate':'one','reference_price_model':'deepseek-flash','usage':{'prompt_tokens':100,'completion_tokens':10,'prompt_tokens_details':{'cached_tokens':0}}}
  records=[{'requestmodel':'switchyard','routing_latency_ms':10,'attempts':[attempt],'errors':[],'transport_succeeded':True}]
  result=summarize(records,table);self.assertEqual(result['fallback_transport_rescues'],0)
 def test_bypass_failure_and_legacy_unknown_excluded_from_decision_timing(self):
  table=json.loads((ROOT/'reference-prices.json').read_text())
  def event(mode,t,**extra):return {'requestmodel':'switchyard','decision_status':mode,'routing_latency_ms':t,'attempts':[],**extra}
  result=summarize([event('visual_bypass',.01),event('call_failed',10000),event('queue_timeout',10000),event('model_choice',900,decision_call_ms=700,decision_queue_ms=200),event(None,.02)],table)
  self.assertEqual(result['automatic_requests'],5);self.assertEqual(result['automatic_decisions'],1)
  self.assertEqual(result['mean_automatic_routing_ms'],900);self.assertEqual(result['p95_automatic_routing_ms'],900)
  self.assertEqual(result['mean_successful_decision_call_ms'],700);self.assertEqual(result['mean_successful_decision_queue_ms'],200)
if __name__=='__main__':unittest.main(verbosity=2)
