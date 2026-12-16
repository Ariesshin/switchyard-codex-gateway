"""User-defined tier candidates. No provider credentials, implicit routes or network.
Ranking scores are raw model preference, NOT calibrated completion probabilities.
"""
import math
import tomllib
from .core import ContractError


def load(path):
    with open(path,'rb') as f: config=tomllib.load(f)
    return validate(config)


def validate(config, *, allow_empty=False):
    if not isinstance(config, dict): raise ContractError('invalid_candidate_pool_schema')
    if set(config)!={'schema_version','policy','candidates'} or type(config['schema_version']) is not int or config['schema_version']!=1:
        raise ContractError('invalid_candidate_pool_schema')
    policy=config['policy']
    if not isinstance(policy,dict): raise ContractError('invalid_pool_policy')
    required_policy={'default_tier','max_total_attempts','total_deadline_seconds','allow_cross_tier_downgrade','retry_after_output_started'}
    if not required_policy <= set(policy) or set(policy)-required_policy-{'auto_cross_tier_fallback'}:
        raise ContractError('invalid_pool_policy')
    if type(policy.get('auto_cross_tier_fallback',False)) is not bool:
        raise ContractError('invalid_auto_cross_tier_fallback')
    if policy['default_tier'] not in ('efficient','capable'): raise ContractError('invalid_default_tier')
    for key,upper in [('max_total_attempts',10),('total_deadline_seconds',600)]:
        if type(policy[key]) is not int or not 1<=policy[key]<=upper: raise ContractError('invalid_pool_budget')
    if policy['allow_cross_tier_downgrade'] is not False or policy['retry_after_output_started'] is not False:
        raise ContractError('unsafe_implicit_fallback_policy')
    candidates=config['candidates']
    if not isinstance(candidates,list) or len(candidates)>32 or (not allow_empty and not candidates): raise ContractError('invalid_pool_size')
    ids=set();routes=set()
    required={'id','tier','route','model','channel','reference_price_model','input_modalities','tool_calls','enabled','priority'}
    for c in candidates:
        if not isinstance(c,dict) or set(c)!=required: raise ContractError('invalid_candidate_schema')
        for key in ('id','route','model','channel','reference_price_model'):
            if not isinstance(c[key],str) or not c[key] or len(c[key])>128:raise ContractError('invalid_candidate_identifier')
        if c['id'] in ids or c['route'] in routes:raise ContractError('duplicate_candidate_or_route')
        ids.add(c['id']);routes.add(c['route'])
        if c['tier'] not in ('efficient','capable'):raise ContractError('invalid_candidate_tier')
        if type(c['enabled']) is not bool or type(c['tool_calls']) is not bool:raise ContractError('invalid_candidate_flags')
        if type(c['priority']) is not int or not 0<=c['priority']<=1000:raise ContractError('invalid_candidate_priority')
        modalities=c['input_modalities']
        if (not isinstance(modalities,list) or 'text' not in modalities or
                any(m not in ('text','image') for m in modalities) or len(set(modalities))!=len(modalities)):
            raise ContractError('invalid_candidate_modalities')
    return config


def rank(config,tier,preferences=None,unavailable=(),needs_image=False,needs_tools=False):
    if tier not in ('efficient','capable'):raise ContractError('invalid_selected_tier')
    preferences={} if preferences is None else preferences
    ids={c['id'] for c in config['candidates']}
    if not isinstance(preferences,dict) or set(preferences)-ids:raise ContractError('unknown_candidate_preference')
    for value in preferences.values():
        if type(value) not in (int,float) or not math.isfinite(value) or not 0<=value<=1:raise ContractError('invalid_candidate_score')
    eligible=[c for c in config['candidates'] if c['tier']==tier and c['enabled'] and c['id'] not in unavailable
              and (not needs_image or 'image' in c['input_modalities']) and (not needs_tools or c['tool_calls'])]
    # Missing candidate-specific probabilities are never invented from the tier
    # score. They use explicit operator priority until a valid score is supplied.
    return sorted(eligible,key=lambda c:(-preferences.get(c['id'],0),c['priority'],c['id']))


def retry_allowed(status,output_started=False,tool_delivery_started=False):
    if output_started or tool_delivery_started:return False
    return status in (408,429,500,502,503,504,'transport','timeout')
