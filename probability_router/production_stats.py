"""Read bounded production usage metadata; do not infer unobserved task quality."""
import argparse,json,math,statistics
from collections import Counter
from pathlib import Path
from .pricing import ReferencePrices
from . import stage_policy
ROOT=Path(__file__).resolve().parents[1]


def normalized(usage):
 if not isinstance(usage,dict):return None
 output=usage.get('completion_tokens',usage.get('output_tokens'))
 if 'prompt_tokens' in usage:
  total=usage['prompt_tokens'];details=usage.get('prompt_tokens_details') or usage.get('input_tokens_details') or {}
  if not isinstance(details,dict):return None
  read=details.get('cached_tokens',usage.get('prompt_cache_hit_tokens'))
  write=details.get('cache_write_tokens',details.get('cached_creation_tokens',details.get('cache_creation_tokens',usage.get('cache_creation_input_tokens',0))))
 elif 'input_tokens' in usage:
  # Anthropic raw input excludes cache buckets; Responses input includes them.
  if 'cache_read_input_tokens' in usage or 'cache_creation_input_tokens' in usage:
   read=usage.get('cache_read_input_tokens');write=usage.get('cache_creation_input_tokens',0)
   total=usage['input_tokens']+read+write if all(type(n) is int for n in (usage['input_tokens'],read,write)) else None
  else:
   details=usage.get('input_tokens_details') or {}
   if not isinstance(details,dict):return None
   total=usage['input_tokens'];read=details.get('cached_tokens');write=0
 else:return None
 if any(n is not None and (type(n) is not int or n<0 or n>2**63-1) for n in (total,read,write,output)):return None
 if None not in (total,read,write) and read+write>total:return None
 result={'input_total':total,'cache_read':read,'cache_write':write,'output_counted':output,'output_includes_billable_reasoning':True}
 creation=usage.get('cache_creation',{})
 if write and isinstance(creation,dict) and creation.get('ephemeral_5m_input_tokens')==write:result['cache_write_ttl_seconds']=300
 if write and isinstance(creation,dict) and creation.get('ephemeral_1h_input_tokens')==write:result['cache_write_ttl_seconds']=3600
 return result


def summarize(records,table):
 prices=ReferencePrices(table);groups={};route_times=[];call_times=[];queue_times=[];decision_modes=Counter();rescues=0;requests=0;automatic=0
 policy_modes=Counter();policy_times=[]
 for event in records:
  if not isinstance(event,dict) or not isinstance(event.get('attempts'),list):continue
  requests+=1
  t=event.get('routing_latency_ms')
  if event.get('requestmodel')=='switchyard':
   automatic+=1
   mode=event.get('decision_status')
   if not mode:mode='legacy_model_choice' if event.get('probabilities') else 'legacy_unknown'
   decision_modes[mode]+=1
   if mode in ('model_choice','legacy_model_choice') and type(t) in (float,int):route_times.append(t)
   if mode=='model_choice' and type(event.get('decision_call_ms')) in (float,int):call_times.append(event['decision_call_ms'])
   if mode=='model_choice' and type(event.get('decision_queue_ms')) in (float,int):queue_times.append(event['decision_queue_ms'])
  elif event.get('requestmodel')==stage_policy.MODEL_ID:
   mode=event.get('decision_status') or 'unknown'
   policy_modes[mode]+=1
   if event.get('tier') in ('efficient','capable') and type(t) in (float,int):policy_times.append(t)
  attempts=[a for a in event['attempts'] if isinstance(a,dict)]
  rescues+=len(attempts)>1 and event.get('transport_succeeded') is True
  for attempt in attempts:
   key=attempt.get('candidate','unknown')
   if not isinstance(key,str):continue
   g=groups.setdefault(key,{'attempts':0,'known_cost_attempts':0,'known_cost_usd':0.,'input_total':0,'cache_read':0,'known_cache_attempts':0,'unknown_reasons':Counter()})
   g['attempts']+=1
   usage=normalized(attempt.get('usage'))
   try:cost=prices.cost_attempt({'model_id':attempt.get('reference_price_model','unknown'),'usage':usage})
   except ValueError:cost={'cost':None,'unknown_reason':'usage_contract_unverified'}
   if cost['cost'] is None:g['unknown_reasons'][cost.get('unknown_reason','unknown')]+=1
   else:g['known_cost_attempts']+=1;g['known_cost_usd']+=cost['cost']
   if usage and type(usage['input_total']) is int and type(usage['cache_read']) is int:
    g['known_cache_attempts']+=1;g['input_total']+=usage['input_total'];g['cache_read']+=usage['cache_read']
 for group in groups.values():
  group['total_cost_usd']=group['known_cost_usd'] if group['known_cost_attempts']==group['attempts'] else None
  group['cache_hit_token_ratio']=group['cache_read']/group['input_total'] if group['input_total'] else None
  group['unknown_reasons']=dict(group['unknown_reasons'])
 return {'production_requests':requests,'by_candidate':groups,'fallback_transport_rescues':rescues,
   'automatic_requests':automatic,'decision_modes':dict(decision_modes),
   'policy_requests':sum(policy_modes.values()),'policy_modes':dict(policy_modes),
   'mean_policy_routing_ms':statistics.mean(policy_times) if policy_times else None,
  'mean_successful_decision_call_ms':statistics.mean(call_times) if call_times else None,
  'mean_successful_decision_queue_ms':statistics.mean(queue_times) if queue_times else None,
  'routing_timing_basis':'Successful model choices only; bypasses/failures excluded; historical call/queue split unknown',
  'automatic_decisions':len(route_times),'mean_automatic_routing_ms':statistics.mean(route_times) if route_times else None,
  'p95_automatic_routing_ms':sorted(route_times)[math.ceil(.95*len(route_times))-1] if route_times else None,
  'cost_basis':'reference estimate for execution attempts, not a bill; advisor usage reported separately','business_quality':None,
  'cache_change_attribution':'Unknown without reliable same-task grouping and matched counterfactual. No cross-channel cache sharing assumed.'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--log', type=Path, default=ROOT / 'logs/decisions.jsonl')
    args = parser.parse_args()

    def records():
        if not args.log.exists():
            return
        with args.log.open(encoding='utf-8', errors='replace') as source:
            for line in source:
                if len(line) > 65536:
                    continue
                try:
                    yield json.loads(line)
                except (ValueError, RecursionError):
                    continue

    prices = ROOT / 'reference-prices.json'
    table = json.loads(prices.read_text()) if prices.is_file() else {'schema_version': 1, 'prices': []}
    print(json.dumps(summarize(records(), table), ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
