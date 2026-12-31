"""Provider-reported request metadata; never retain request or response bodies."""

from collections import Counter
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import math
import time
from typing import Any
from uuid import uuid4


FIELDS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")
DETAIL_FIELDS = ("reasoning_tokens", "tool_input_tokens", "provider_total_tokens")


def count(value):
    return value if type(value) is int and 0 <= value <= 2**63 - 1 else None


def normalize_usage(raw, protocol):
    raw = raw if isinstance(raw, dict) else {}
    if protocol == "anthropic_messages":
        values = [raw.get(name) for name in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")]
        semantics = "excluded"
    elif protocol == "gemini":
        values = [raw.get(name) for name in ("promptTokenCount", "candidatesTokenCount", "cachedContentTokenCount", "cacheWriteTokenCount")]
        semantics = "included"
    else:
        details = raw.get("prompt_tokens_details") or raw.get("input_tokens_details") or {}
        details = details if isinstance(details, dict) else {}
        values = [raw.get("prompt_tokens", raw.get("input_tokens")), raw.get("completion_tokens", raw.get("output_tokens")), raw.get("prompt_cache_hit_tokens", details.get("cached_tokens")), raw.get("cache_creation_input_tokens")]
        semantics = "included"
    result = dict(zip(FIELDS, map(count, values)))
    result.update(dict.fromkeys(DETAIL_FIELDS))
    if protocol == "gemini":
        result.update(reasoning_tokens=count(raw.get("thoughtsTokenCount")), tool_input_tokens=count(raw.get("toolUsePromptTokenCount")), provider_total_tokens=count(raw.get("totalTokenCount")))
        if result["input_tokens"] is not None and result["tool_input_tokens"] is not None:
            result["input_tokens"] += result["tool_input_tokens"]
        if result["output_tokens"] is not None and result["reasoning_tokens"] is not None:
            result["output_tokens"] += result["reasoning_tokens"]
    result["cache_input_semantics"] = semantics
    if semantics == "included" and result["input_tokens"] is not None and result["cache_read_tokens"] is not None and result["cache_read_tokens"] > result["input_tokens"]:
        result["cache_read_tokens"] = None
    complete = result["input_tokens"] is not None and result["output_tokens"] is not None
    if semantics == "excluded":
        complete = complete and result["cache_read_tokens"] is not None and result["cache_write_tokens"] is not None
    if result["provider_total_tokens"] is not None:
        complete = complete and result["provider_total_tokens"] == (result["input_tokens"] or 0) + (result["output_tokens"] or 0)
    result["completeness"] = "complete" if complete else "partial" if any(result[key] is not None for key in FIELDS) else "unknown"
    return result


def checked_observation(value):
    if not isinstance(value, dict):
        raise ValueError("Invalid usage metadata")
    result: dict[str, Any] = {}
    for key in ("request_id", "task_id", "agent", "model", "protocol", "timestamp", "status"):
        item = value.get(key)
        if not isinstance(item, str) or len(item) > 200 or any(ord(character) < 32 for character in item):
            raise ValueError("Invalid usage identity")
        result[key] = item
    if value.get("cache_input_semantics") not in {"included", "excluded", "unknown"} or value.get("completeness") not in {"complete", "partial", "unknown"}:
        raise ValueError("Invalid usage semantics")
    for key in (*FIELDS, *DETAIL_FIELDS):
        result[key] = count(value.get(key))
    for key in ("cache_input_semantics", "completeness"):
        result[key] = value[key]
    if result["cache_input_semantics"] == "included" and result["input_tokens"] is not None and result["cache_read_tokens"] is not None and result["cache_read_tokens"] > result["input_tokens"]:
        result["cache_read_tokens"] = None
    complete = result["input_tokens"] is not None and result["output_tokens"] is not None
    if result["cache_input_semantics"] == "excluded":
        complete = complete and result["cache_read_tokens"] is not None and result["cache_write_tokens"] is not None
    if result["provider_total_tokens"] is not None:
        complete = complete and result["provider_total_tokens"] == (result["input_tokens"] or 0) + (result["output_tokens"] or 0)
    result["completeness"] = "complete" if complete else "partial" if any(result[key] is not None for key in FIELDS) else "unknown"
    result["cost_source"] = "unknown"
    duration = value.get("duration_ms")
    result["duration_ms"] = duration if isinstance(duration, (int, float)) and not isinstance(duration, bool) and math.isfinite(duration) and 0 <= duration <= 2**63 - 1 else None
    if result["status"] not in {"running", "completed", "failed", "interrupted"}:
        raise ValueError("Invalid request status")
    return result


class ObservedModel:
    def __init__(self, model, emit, identity):
        self.model, self.emit, self.identity = model, emit, identity
        if not callable(getattr(model, "stream", None)):
            setattr(self, "stream", None)

    def __getattr__(self, name):
        return getattr(self.model, name)

    def _start(self):
        return {**self.identity(), "request_id": str(uuid4()), "timestamp": datetime.now(timezone.utc).isoformat(), "status": "running", "duration_ms": None, **normalize_usage(None, "unknown")}

    def _send(self, observation):
        self.emit({"type": "custom", "usage_observation": checked_observation(observation)})

    def _request(self, method, messages, tools, options, streaming):
        observation = self._start()
        started = time.monotonic()
        self._send(observation)
        raw = {}
        def received(value):
            if isinstance(value, dict):
                raw.update(value)
                observation.update(normalize_usage(raw, observation["protocol"]))
                self._send(observation)
        previous = getattr(self.model, "_usage_observer", None)
        self.model._usage_observer = received
        try:
            if streaming:
                iterator = method(messages, tools, **options)
                try:
                    for event in iterator:
                        if event.get("type") == "done":
                            received(event.get("usage"))
                            observation["status"] = "completed"
                        yield event
                finally:
                    close = getattr(iterator, "close", None)
                    if callable(close):
                        close()
            else:
                response = method(messages, tools, **options)
                received(response.get("usage"))
                observation["status"] = "completed"
                yield response
        except GeneratorExit:
            if observation["status"] == "running":
                observation["status"] = "interrupted"
            raise
        except BaseException:
            observation["status"] = "failed"
            raise
        finally:
            self.model._usage_observer = previous
            observation.update(normalize_usage(raw, observation["protocol"]))
            if observation["status"] == "running":
                observation["status"] = "interrupted"
            observation["duration_ms"] = (time.monotonic() - started) * 1000
            self._send(observation)

    def complete(self, messages, tools=None, **options):
        request = self._request(self.model.complete, messages, tools, options, False)
        try:
            return next(request)
        finally:
            request.close()

    def stream(self, messages, tools=None, **options):
        yield from self._request(self.model.stream, messages, tools, options, True)


def summarize(records):
    unique: dict[str, dict] = {}
    for raw in records:
        record = checked_observation(raw)
        identifier = record["request_id"]
        if identifier not in unique or unique[identifier]["status"] == "running":
            unique[identifier] = record
    rows = list(unique.values())
    totals = {key: sum(record[key] for record in rows if record[key] is not None) for key in FIELDS}
    supplied = {key: sum(record[key] is not None for record in rows) for key in FIELDS}
    total = totals["input_tokens"] + totals["output_tokens"]
    total += sum((record["cache_read_tokens"] or 0) + (record["cache_write_tokens"] or 0) for record in rows if record["cache_input_semantics"] == "excluded")
    for record in rows:
        if record["protocol"] == "gemini":
            known = (record["input_tokens"] or 0) + (record["output_tokens"] or 0)
            extra = (record["tool_input_tokens"] or 0) if record["input_tokens"] is None else 0
            extra += (record["reasoning_tokens"] or 0) if record["output_tokens"] is None else 0
            total += max(extra, (record["provider_total_tokens"] or 0) - known)
    return {"requests": len(rows), "classes": dict(Counter(record["completeness"] for record in rows)), "tokens": totals, "supplied": supplied, "confirmed_total": total, "records": rows,
            "has_confirmed": any(record.get(key) is not None for record in rows for key in (*FIELDS, *DETAIL_FIELDS))}


def estimate(record, pricing):
    if not pricing:
        return None
    required = ("currency", "version", "input", "output", "cache_read", "cache_write")
    if not isinstance(pricing, dict) or set(pricing) != set(required) or not isinstance(pricing["currency"], str) or not pricing["currency"].isascii() or not pricing["currency"].isalpha() or len(pricing["currency"]) != 3 or not isinstance(pricing["version"], str) or not pricing["version"] or len(pricing["version"]) > 80:
        raise ValueError("Price requires currency, version, input/output/cache_read/cache_write per million")
    try:
        rates = {key: Decimal(str(pricing[key])) for key in required[2:]}
    except InvalidOperation:
        raise ValueError("Invalid price") from None
    if any(not number.is_finite() or number < 0 or number > 1000000 for number in rates.values()):
        raise ValueError("Invalid price")
    if record["input_tokens"] is None or record["output_tokens"] is None or record["cache_input_semantics"] == "unknown":
        return None
    if record.get("provider_total_tokens") is not None and record["provider_total_tokens"] != record["input_tokens"] + record["output_tokens"]:
        return None
    read, write = record["cache_read_tokens"], record["cache_write_tokens"]
    if read is None and rates["cache_read"] != rates["input"]:
        return None
    if write is None and record["cache_input_semantics"] == "excluded":
        return None
    incoming = record["input_tokens"]
    if record["cache_input_semantics"] == "included":
        if write not in (None, 0):
            return None
        incoming -= read or 0
    return (incoming * rates["input"] + record["output_tokens"] * rates["output"] + (read or 0) * rates["cache_read"] + (write or 0) * rates["cache_write"]) / Decimal(1000000)


def render_usage(records, *, task_id=None, now=None, pricing=None, truncated=False):
    report = summarize(records)
    rows = ["USAGE · Provider-confirmed tokens", "Scope: retained workspace session records; older records may be missing.", "No token estimates. Context occupancy: unknown."]
    if truncated:
        rows.append("History incomplete / unavailable; missing records do not mean zero usage.")
    def section(title, selected):
        summary = summarize(selected)
        if not selected:
            rows.append(title + ": no recorded requests (not proof of zero usage)")
            return
        counts = summary["classes"]
        confirmed = f"confirmed {summary['confirmed_total']} tokens" if summary["has_confirmed"] else "confirmed tokens: not provided"
        rows.append(f"{title}: {confirmed} · {summary['requests']} requests · complete {counts.get('complete', 0)} / partial {counts.get('partial', 0)} / unknown {counts.get('unknown', 0)}")
        rows.append("  Request status: " + ", ".join(f"{status} {number}" for status, number in sorted(Counter(record["status"] for record in selected).items())))
        for key in FIELDS:
            supplied = summary["supplied"][key]
            rows.append(f"  {key}: {summary['tokens'][key] if supplied else 'not provided'} · coverage {supplied}/{summary['requests']}")
        for key in DETAIL_FIELDS:
            supplied = [record[key] for record in selected if record[key] is not None]
            if supplied:
                rows.append(f"  {key}: {sum(supplied)} · coverage {len(supplied)}/{len(selected)} · detail, not added again")
        durations = [record["duration_ms"] for record in selected if record["duration_ms"] is not None]
        rows.append(f"  Request duration: {sum(durations):.0f} ms · coverage {len(durations)}/{len(selected)}")
        rates = {key: value for key, value in pricing.items() if key not in {"model", "protocol"}} if pricing else None
        values = [estimate(record, rates) if pricing and record["model"] == pricing["model"] and record["protocol"] == pricing["protocol"] else None for record in selected]
        if pricing and any(value is not None for value in values):
            rows.append(f"  Configured-price estimate: {sum(value for value in values if value is not None)} {pricing['currency']} · version {pricing['version']} · priced {sum(value is not None for value in values)}/{len(values)}; not an invoice")
        else:
            rows.append("  Cost: unknown (no provider bill / applicable price)")
    current = [record for record in report["records"] if record["task_id"] == task_id] if task_id else []
    section("Current task", current)
    for field, title in (("model", "Model"), ("agent", "Agent")):
        groups = sorted({record[field] for record in report["records"]})
        for value in groups[:32]:
            section(f"{title} {value}", [record for record in report["records"] if record[field] == value])
        if len(groups) > 32:
            rows.append(f"{title}: additional groups omitted; time totals include all retained records.")
    now = now or datetime.now(timezone.utc)
    midnight = now.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    rows.append("Observed: " + now.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"))
    for days, title in ((1, "Today"), (7, "7 days"), (30, "30 days")):
        start = midnight - timedelta(days=days - 1)
        selected = []
        for record in report["records"]:
            try:
                stamp = datetime.fromisoformat(record["timestamp"])
                if stamp.tzinfo is not None and start <= stamp <= now:
                    selected.append(record)
            except ValueError:
                pass
        section(f"{title} (UTC since {start:%m-%d})", selected)
    return "\n".join(rows)
