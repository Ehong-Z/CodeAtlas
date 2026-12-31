"""Measured task usage and explicitly priced, read-only batch reports."""

from decimal import Decimal, InvalidOperation, localcontext
import math


def token_usage(value):
    if not isinstance(value, dict):
        return None
    details = value.get("prompt_tokens_details")
    cached = value.get("prompt_cache_hit_tokens", details.get("cached_tokens", 0) if isinstance(details, dict) else 0)
    counts = (value.get("prompt_tokens"), value.get("completion_tokens"), cached)
    if any(type(count) is not int or not 0 <= count <= 2**63 - 1 for count in counts):
        return None
    if cached > value["prompt_tokens"]:
        return None
    return dict(zip(("input_tokens", "output_tokens", "cached_input_tokens"), counts))


def turn_metrics(turn=None, *, unknown=False):
    events = turn.events if turn is not None else []
    finished = [event for event in events if event.get("type") == "model_finished"]
    reported = [event["token_usage"] for event in finished if token_usage_from_event(event) is not None]
    approvals = [event for event in events if event.get("type") == "approval_decided"]
    calls = turn.model_calls if turn is not None else 0
    return {
        "model_calls": calls,
        "reported_calls": len(reported),
        **{name: sum(item[name] for item in reported) for name in ("input_tokens", "output_tokens", "cached_input_tokens")},
        "model_ms": sum(event.get("elapsed_ms", 0) for event in finished),
        "approval_count": len(approvals),
        "approval_wait_ms": sum(event.get("approval_wait_ms", 0) for event in approvals),
        "complete": not unknown and calls == len(reported),
    }


def token_usage_from_event(event):
    value = event.get("token_usage")
    if not isinstance(value, dict):
        return None
    return token_usage({"prompt_tokens": value.get("input_tokens"),
                        "completion_tokens": value.get("output_tokens"),
                        "prompt_cache_hit_tokens": value.get("cached_input_tokens")})


def validate_metrics(value):
    if not isinstance(value, dict) or set(value) != set(turn_metrics()):
        raise ValueError("invalid task metrics")
    for name, number in value.items():
        if name == "complete":
            valid = type(number) is bool
        elif name.endswith("_ms"):
            valid = type(number) in (int, float) and math.isfinite(number) and 0 <= number <= 2**63 - 1
        else:
            valid = type(number) is int and 0 <= number <= 2**63 - 1
        if not valid:
            raise ValueError("invalid task metric value")
    if (value["reported_calls"] > value["model_calls"] or value["cached_input_tokens"] > value["input_tokens"]
            or value["reported_calls"] == 0 and any(value[name] for name in ("input_tokens", "output_tokens", "cached_input_tokens"))
            or value["complete"] and value["reported_calls"] != value["model_calls"]):
        raise ValueError("inconsistent task metrics")
    return value


def batch_statistics(state, pricing=None):
    records = list(state["tasks"].values())
    measurements = [validate_metrics(record["metrics"]) for record in records]
    totals = {name: sum(item[name] for item in measurements) for name in turn_metrics() if name != "complete"}
    totals["complete"] = all(item["complete"] and record["usage_known"] for item, record in zip(measurements, records))
    result = {"metrics": totals, "tasks": len(records),
              "reserved_budget": {name: sum(record["task"]["role"]["budget"][name] for record in records)
                                  for name in ("max_model_turns", "max_tool_calls", "max_output_chars", "max_repair_attempts")},
              "cost": None}
    if pricing is None:
        return result
    required = {"input_usd_per_million", "output_usd_per_million", "cached_input_usd_per_million", "budget_usd"}
    if not isinstance(pricing, dict) or set(pricing) != required:
        raise ValueError("pricing requires input/output/cached_input_usd_per_million and budget_usd")
    rates = {}
    for name, raw in pricing.items():
        if not isinstance(raw, str) or len(raw) > 40:
            raise ValueError("prices must be decimal strings")
        try:
            number = Decimal(raw)
        except InvalidOperation:
            raise ValueError("invalid price") from None
        if not number.is_finite() or not 0 <= number <= 1_000_000:
            raise ValueError("invalid price")
        if not -12 <= int(number.as_tuple().exponent) <= 6:
            raise ValueError("invalid price")
        rates[name] = number
    with localcontext() as context:
        context.prec = 96
        cost = ((totals["input_tokens"] - totals["cached_input_tokens"]) * rates["input_usd_per_million"]
                + totals["cached_input_tokens"] * rates["cached_input_usd_per_million"]
                + totals["output_tokens"] * rates["output_usd_per_million"]) / 1_000_000
        result["cost"] = {"currency": "USD", "pricing": pricing,
                          "reported_usage_estimate_usd": str(cost),
                          "total_estimate_usd": str(cost) if totals["complete"] else None,
                          "remaining_budget_usd": str(rates["budget_usd"] - cost) if totals["complete"] else None,
                          "budget_enforced": False}
    return result
