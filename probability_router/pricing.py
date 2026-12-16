"""Explicit reference prices and a reasoning-inclusive, disjoint usage contract."""
from datetime import date
from decimal import Decimal
import math
from urllib.parse import urlparse


class ContractError(ValueError):
    """Malformed input, rather than merely unavailable measurement."""


def exact_keys(value, required, optional=(), label="object"):
    if not isinstance(value, dict):
        raise ContractError(f"{label} must be an object")
    if set(value) - set(required) - set(optional) or set(required) - set(value):
        raise ContractError(f"{label} has missing or unsupported keys")


def text(value, label):
    if not isinstance(value, str) or not value or len(value) > 512:
        raise ContractError(f"{label} must be a nonempty bounded string")
    return value


def number(value, label, integer=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ContractError(f"{label} must be a nonnegative number")
    try:
        valid = math.isfinite(value) and value >= 0
    except OverflowError:
        valid = False
    if not valid or (integer and not isinstance(value, int)):
        raise ContractError(f"{label} must be finite and nonnegative" + (" integer" if integer else ""))
    return value


class ReferencePrices:
    """One explicit table shared by every arm; no aliases or fallback rates."""
    def __init__(self, table):
        exact_keys(table, {"schema_version", "prices"}, label="price table")
        if type(table["schema_version"]) is not int or table["schema_version"] != 1:
            raise ContractError("unsupported price table schema")
        if not isinstance(table["prices"], list) or len(table["prices"]) > 1000:
            raise ContractError("prices must be a bounded list")
        self._prices = {}
        currencies = set()
        required = {"model_id", "currency", "source_url", "as_of", "input_per_million", "cache_read_per_million", "output_per_million"}
        for price in table["prices"]:
            exact_keys(price, required, {"cache_write_per_million", "cache_write_ttl_seconds", "long_context"}, "price")
            price = dict(price)
            model = text(price["model_id"], "model_id")
            if model in self._prices:
                raise ContractError("duplicate exact model price")
            currency = text(price["currency"], "currency")
            if len(currency) != 3 or not currency.isascii() or not currency.isalpha() or currency.upper() != currency:
                raise ContractError("currency must be an uppercase three-letter code")
            currencies.add(currency)
            source = urlparse(text(price["source_url"], "source_url"))
            if source.scheme not in ("https", "http") or not source.netloc or source.username or source.password:
                raise ContractError("source_url must be a public HTTP(S) URL without credentials")
            try:
                stamp = text(price["as_of"], "as_of")
                if date.fromisoformat(stamp).isoformat() != stamp:
                    raise ValueError()
            except ValueError as exc:
                raise ContractError("as_of must be YYYY-MM-DD") from exc
            for key in (required | {"cache_write_per_million"}) - {"model_id", "currency", "source_url", "as_of"}:
                if key in price and price[key] is not None:
                    number(price[key], key)
            if 'cache_write_ttl_seconds' in price:
                number(price['cache_write_ttl_seconds'], 'cache_write_ttl_seconds', integer=True)
                if price['cache_write_ttl_seconds'] <= 0:
                    raise ContractError('cache write TTL must be positive')
            if 'long_context' in price:
                rule = price['long_context']
                exact_keys(rule, {'above_input_tokens', 'input_multiplier', 'cache_multiplier', 'output_multiplier'}, label='long_context')
                number(rule['above_input_tokens'], 'above_input_tokens', integer=True)
                for key in ('input_multiplier', 'cache_multiplier', 'output_multiplier'):
                    number(rule[key], key)
                    if rule[key] <= 0: raise ContractError('long-context multipliers must be positive')
            self._prices[model] = price
        if len(currencies) > 1:
            raise ContractError("a comparison requires one currency; FX conversion is not inferred")
        self.currency = next(iter(currencies), None)

    def metadata(self):
        return [dict(self._prices[key]) for key in sorted(self._prices)]

    def cost_attempt(self, attempt):
        exact_keys(attempt, {"model_id", "usage"}, label="attempt")
        model = text(attempt["model_id"], "model_id")
        usage, reason = normalize_usage(attempt["usage"])
        price = self._prices.get(model)
        if reason:
            return {"cost": None, "unknown_reason": reason, "normalized_usage": usage}
        if price is None:
            return {"cost": None, "unknown_reason": "unknown_model_price", "normalized_usage": usage}
        if any(price[key] is None for key in ("input_per_million", "cache_read_per_million", "output_per_million")):
            return {"cost": None, "unknown_reason": "unknown_reference_rate", "normalized_usage": usage}
        if usage["cache_write"] and price.get("cache_write_per_million") is None:
            return {"cost": None, "unknown_reason": "missing_cache_write_price", "normalized_usage": usage}
        if usage['cache_write'] and 'cache_write_ttl_seconds' in price:
            if attempt['usage'].get('cache_write_ttl_seconds') != price['cache_write_ttl_seconds']:
                return {'cost': None, 'unknown_reason': 'unknown_or_unmatched_cache_write_ttl', 'normalized_usage': usage}
        input_factor = cache_factor = output_factor = Decimal(1)
        rule = price.get('long_context')
        input_total = usage['input_uncached'] + usage['cache_read'] + usage['cache_write']
        if rule and input_total > rule['above_input_tokens']:
            input_factor = Decimal(str(rule['input_multiplier']))
            cache_factor = Decimal(str(rule['cache_multiplier']))
            output_factor = Decimal(str(rule['output_multiplier']))
        total = sum(Decimal(usage[count]) * Decimal(str(price[rate])) * factor for count, rate, factor in (
            ('input_uncached', 'input_per_million', input_factor),
            ('cache_read', 'cache_read_per_million', cache_factor),
            ('output_counted', 'output_per_million', output_factor)))
        if usage['cache_write']:
            total += Decimal(usage['cache_write']) * Decimal(str(price['cache_write_per_million'])) * cache_factor
        cost = float(total / Decimal(1_000_000))
        number(cost, "calculated cost")
        if total > 0 and cost == 0:
            raise ContractError("positive reference cost cannot be represented without underflow")
        return {"cost": cost, "unknown_reason": None, "normalized_usage": usage}


def normalize_usage(usage):
    """input_total includes cache hits AND writes, all three input buckets disjoint.

    output_counted MUST already include all billable reasoning. Never add a
    reasoning counter a second time. Missing counts mean unknown, never zero.
    Absence of optional cache_write explicitly means no separately billed writes.
    """
    if usage is None:
        return None, "unknown_usage"
    allowed = {"input_total", "cache_read", "cache_write", "cache_write_ttl_seconds", "output_counted", "output_includes_billable_reasoning"}
    if not isinstance(usage, dict) or set(usage) - allowed:
        raise ContractError("usage must contain only the documented normalized source keys")
    for key in allowed - {"output_includes_billable_reasoning"}:
        if key in usage and usage[key] is not None:
            number(usage[key], key, integer=True)
    if usage.get("output_includes_billable_reasoning") is not True:
        raise ContractError("output_counted must explicitly include billable reasoning upfront")
    for key in ("input_total", "cache_read", "output_counted"):
        if key not in usage or usage[key] is None:
            return None, "unknown_usage_count"
    if "cache_write" in usage and usage["cache_write"] is None:
        return None, "unknown_usage_count"
    read, write = usage["cache_read"], usage.get("cache_write", 0)
    if read + write > usage["input_total"]:
        raise ContractError("cache_read and cache_write are disjoint subsets of input_total")
    return {"input_uncached": usage["input_total"] - read - write,
            "cache_read": read, "cache_write": write,
            "output_counted": usage["output_counted"]}, None
