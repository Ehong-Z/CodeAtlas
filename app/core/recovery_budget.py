"""Shared prepaid recovery ledger; uncertain charges never release reservations."""

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import stat
from decimal import Decimal, InvalidOperation, localcontext
from uuid import uuid4

from app.agent.persistence import PersistenceError, validate_state_directory
from app.agent.task_metrics import token_usage
from app.core.workspace_lock import WorkspaceBusyError, workspace_write_scope
from app.models.model import ModelError
from app.policy.paths import _check_existing_components


def _money(value, *, positive=False):
    if not isinstance(value, str) or len(value) > 40:
        raise ValueError("Budget amounts must be decimal strings.")
    try:
        amount = Decimal(value)
    except InvalidOperation:
        raise ValueError("Invalid budget amount.") from None
    if (not amount.is_finite() or not 0 <= amount <= 1_000_000
            or not -12 <= int(amount.as_tuple().exponent) <= 6 or positive and amount == 0):
        raise ValueError("Invalid budget amount.")
    return amount


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True, allow_nan=False).encode()).hexdigest()


def _policy_digest(ledger, run):
    policy = {key: ledger[key] for key in
              ("recovery_policy", "rates_per_million", "single_run_limit", "batch_limit")}
    if run in ledger.get("run_limits", {}):
        policy["run_limit"] = {"run_id": run, "limit_usd": ledger["run_limits"][run]}
    return _digest(policy)


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("The budget ledger contains duplicate fields.")
        result[key] = value
    return result


class RecoveryBudget:
    def __init__(self, config, workspace):
        self.path = Path(config.recovery_budget_file)
        self.workspace = workspace
        self.identity = {name: getattr(config, name) for name in
                         ("model_endpoint", "model_name", "model_protocol")}
        self._preview_entry = None

    def _check_path(self):
        validate_state_directory(self.path.parent, workspace=self.workspace)
        _check_existing_components(self.path)
        metadata = self.path.stat()
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1 or metadata.st_size > 4 * 1024**2:
            raise ValueError("The budget ledger must be a standalone regular file outside the workspace, at most 4 MiB.")

    def _validate(self, ledger):
        if not isinstance(ledger, dict) or ledger.get("currency") != "USD":
            raise ValueError("The budget ledger currency must be USD.")
        if type(ledger.get("halted", False)) is not bool or ledger.get("halted"):
            raise ValueError("The budget ledger is paused; manual reconciliation is required.")
        rates = ledger.get("rates_per_million")
        if not isinstance(rates, dict) or set(rates) != {"input", "output", "cached_input"}:
            raise ValueError("The budget ledger is missing explicit unit prices.")
        for amount in rates.values():
            _money(amount)
        single, batch = (_money(ledger.get(key), positive=True) for key in ("single_run_limit", "batch_limit"))
        if single > batch:
            raise ValueError("The per-attempt limit must not exceed the batch limit.")
        overrides = ledger.get("run_limits", {})
        if (not isinstance(overrides, dict) or len(overrides) > 10000
                or any(not isinstance(run, str) or not run for run in overrides)):
            raise ValueError("Invalid run-specific cost limit.")
        for amount in overrides.values():
            if not single <= _money(amount, positive=True) <= batch:
                raise ValueError("The run-specific cost limit must be between the default per-attempt and batch limits.")
        calls = ledger.get("calls")
        if not isinstance(calls, list) or len(calls) > 10000:
            raise ValueError("Invalid budget call records.")
        attempts = set()
        for call in calls:
            if not isinstance(call, dict) or not isinstance(call.get("run_id"), str) or not call["run_id"]:
                raise ValueError("The budget record is missing the run identity.")
            _money(call.get("charged_usd"))
            if "attempt_id" in call:
                identifier = call["attempt_id"]
                if not isinstance(identifier, str) or not identifier or identifier in attempts:
                    raise ValueError("Invalid or duplicate budget attempt identity.")
                attempts.add(identifier)
        policy = ledger.get("recovery_policy")
        required = {*self.identity, "source_runs", "request_limit_usd", "max_output_tokens"}
        if not isinstance(policy, dict) or set(policy) != required:
            raise ValueError("The ledger is missing an explicit recovery policy.")
        if self.identity["model_protocol"] != "openai_chat" or any(policy[key] != value for key, value in self.identity.items()):
            raise ValueError("Recovery budgets support only openai_chat configurations bound to the current endpoint and model.")
        _money(policy["request_limit_usd"], positive=True)
        if type(policy["max_output_tokens"]) is not int or not 1 <= policy["max_output_tokens"] <= 16384:
            raise ValueError("Invalid recovery output token limit.")
        sources = policy["source_runs"]
        if not isinstance(sources, dict) or len(sources) > 10000 or any(
                not isinstance(key, str) or not key or not isinstance(value, str) or not value
                for key, value in sources.items()):
            raise ValueError("Invalid budget binding between the recovery source and original run.")
        return policy

    @contextmanager
    def _transaction(self, *, write=False):
        temporary = None
        try:
            self._check_path()
            with workspace_write_scope(self.path.parent) as lease, lease._mutex, localcontext() as context:
                context.prec = 96
                self._check_path()
                with self.path.open("rb") as stream:
                    ledger = json.loads(stream.read(4 * 1024**2 + 1), object_pairs_hook=_object)
                self._validate(ledger)
                yield ledger
                if write:
                    payload = json.dumps(ledger, ensure_ascii=True, allow_nan=False, indent=2).encode()
                    if len(payload) > 4 * 1024**2:
                        raise ValueError("Budget ledger size limit exceeded.")
                    temporary = self.path.with_name(self.path.name + "." + str(uuid4()) + ".tmp")
                    descriptor = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                    with os.fdopen(descriptor, "wb") as stream:
                        stream.write(payload)
                        stream.flush()
                        os.fsync(stream.fileno())
                    self._check_path()
                    os.replace(temporary, self.path)
                    if os.name != "nt":
                        directory = os.open(self.path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
                        try:
                            os.fsync(directory)
                        finally:
                            os.close(directory)
        except (OSError, WorkspaceBusyError, UnicodeError, PersistenceError) as error:
            raise ValueError("The shared budget ledger is unavailable; recovery execution is denied.") from error
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def _reservation(self, ledger, attempt, task):
        validate_state_directory(self.path.parent, workspace=task["workspace"])
        policy = ledger["recovery_policy"]
        if any(call.get("attempt_id") == attempt["attempt_id"] for call in ledger["calls"]):
            raise ValueError("This recovery attempt is already reserved; no duplicate authorization or replay is allowed.")
        run = policy["source_runs"].get(attempt["source_session_id"])
        if run is None:
            run = next((call["run_id"] for call in ledger["calls"]
                        if call.get("attempt_id") == attempt["source_session_id"]), None)
        if run is None or not any(call["run_id"] == run and _money(call["charged_usd"]) > 0 for call in ledger["calls"]):
            raise ValueError("The original run is missing its shared budget binding and cost reservation.")
        return self._reservation_for_run(ledger, attempt, task, run)

    def _reservation_for_run(self, ledger, attempt, task, run):
        validate_state_directory(self.path.parent, workspace=task["workspace"])
        policy = ledger["recovery_policy"]
        turns = task["role"]["budget"]["max_model_turns"]
        if type(turns) is not int or not 1 <= turns <= 1000 or task["role"]["model"] != self.identity["model_name"]:
            raise ValueError("Recovery budget task or model mismatch.")
        hold = _money(policy["request_limit_usd"]) * turns
        total = sum((_money(call["charged_usd"]) for call in ledger["calls"]), Decimal(0))
        used = sum((_money(call["charged_usd"]) for call in ledger["calls"] if call["run_id"] == run), Decimal(0))
        run_limit = ledger.get("run_limits", {}).get(run, ledger["single_run_limit"])
        if total + hold > _money(ledger["batch_limit"]) or used + hold > _money(run_limit):
            raise ValueError("The additional recovery reservation exceeds the per-attempt or batch cost limit.")
        return {"run_id": run, "attempt_id": attempt["attempt_id"], "charged_usd": str(hold),
                "reserve_usd": str(hold), "status": "attempt_full_reserve_retained",
                "policy_sha256": _policy_digest(ledger, run),
                "task_sha256": _digest(task), "max_requests": turns, "requests": []}

    def preview(self, attempt, task):
        with self._transaction() as ledger:
            entry = self._reservation(ledger, attempt, task)
            self._preview_entry = entry
            return {"ledger": str(self.path), "run_id": entry["run_id"], "reserve_usd": entry["reserve_usd"],
                    "request_limit_usd": ledger["recovery_policy"]["request_limit_usd"],
                    "max_requests": entry["max_requests"],
                    "max_output_tokens": ledger["recovery_policy"]["max_output_tokens"],
                    "currency": "USD", "unknown_reservations_retained": True}

    def __call__(self, attempt, task):
        with self._transaction(write=True) as ledger:
            entry = self._reservation(ledger, attempt, task)
            if entry != self._preview_entry:
                raise ValueError("The recovery budget preview changed; fresh approval is required.")
            ledger["calls"].append(entry)
        return True

    def _entry(self, ledger, attempt, task):
        entry = next((call for call in ledger["calls"] if call.get("attempt_id") == attempt["attempt_id"]), None)
        policy = _policy_digest(ledger, entry["run_id"]) if entry is not None else None
        if entry is None or entry.get("task_sha256") != _digest(task) or entry.get("policy_sha256") != policy:
            raise ValueError("The recovery reservation, task, or pricing policy changed.")
        expected_requests = task["role"]["budget"]["max_model_turns"]
        if (not isinstance(entry.get("requests"), list) or entry.get("max_requests") != expected_requests
                or type(entry.get("max_requests")) is not int
                or _money(entry["charged_usd"]) != _money(ledger["recovery_policy"]["request_limit_usd"]) * expected_requests
                or entry.get("reserve_usd") != entry["charged_usd"]):
            raise ValueError("Invalid recovery request record.")
        return entry

    def wrap(self, model, attempt, task):
        authority = self

        class MeteredModel:
            def complete(self, messages, tools=None, *, max_tokens=None):
                try:
                    return authority._complete(model, attempt, task, messages, tools, max_tokens)
                except (ValueError, OSError) as error:
                    raise ModelError(str(error), code="configuration_error") from error

        return MeteredModel()

    def _complete(self, model, attempt, task, messages, tools, max_tokens):
        identifier = str(uuid4())
        with self._transaction(write=True) as ledger:
            entry = self._entry(ledger, attempt, task)
            if any(request.get("status") != "usage_reported" for request in entry["requests"]):
                raise ValueError("A model request has unconfirmed costs; further calls or replay are denied.")
            policy, rates = ledger["recovery_policy"], ledger["rates_per_million"]
            if max_tokens is not None and (type(max_tokens) is not int or max_tokens < 1):
                raise ValueError("Invalid output token limit.")
            output = min(max_tokens or policy["max_output_tokens"], policy["max_output_tokens"])
            size = len(json.dumps([messages, tools], ensure_ascii=True, allow_nan=False).encode()) + 4096
            bound = (size * max(_money(rates["input"]), _money(rates["cached_input"]))
                     + output * _money(rates["output"])) / 1_000_000
            if len(entry["requests"]) >= entry["max_requests"] or bound > _money(policy["request_limit_usd"]):
                raise ValueError("The model request exceeds the reserved cost or call limit.")
            entry["requests"].append({"id": identifier, "status": "reserved", "reserve_usd": str(bound)})
        try:
            response = model.complete(messages, tools, max_tokens=output)
        except BaseException:
            with self._transaction(write=True) as ledger:
                entry = self._entry(ledger, attempt, task)
                next(request for request in entry["requests"] if request["id"] == identifier)["status"] = "failed_cost_unknown"
            raise
        blocked = False
        with self._transaction(write=True) as ledger:
            entry = self._entry(ledger, attempt, task)
            request = next(request for request in entry["requests"] if request["id"] == identifier)
            usage = token_usage(response.get("usage")) if isinstance(response, dict) else None
            cost = None
            if usage is not None:
                rates = ledger["rates_per_million"]
                cost = ((usage["input_tokens"] - usage["cached_input_tokens"]) * _money(rates["input"])
                        + usage["cached_input_tokens"] * _money(rates["cached_input"])
                        + usage["output_tokens"] * _money(rates["output"])) / 1_000_000
            request.update(status="usage_reported" if cost is not None else "usage_unknown",
                           usage=usage, actual_usd=None if cost is None else str(cost))
            if usage is None or cost is None or cost > _money(request["reserve_usd"]) or usage["output_tokens"] > output:
                ledger["halted"] = blocked = True
                if cost is not None:
                    known = sum((Decimal(item["actual_usd"]) if item.get("actual_usd") is not None
                                 else Decimal(item["reserve_usd"]) for item in entry["requests"]), Decimal(0))
                    entry["charged_usd"] = str(max(Decimal(entry["charged_usd"]), known))
        if blocked:
            raise ValueError("Model usage is unknown or exceeds the estimated upper bound; the ledger is paused and all reservations are retained.")
        return response


def recovery_budget_for(config, conversation):
    return None if config.recovery_budget_file is None else RecoveryBudget(config, conversation.workspace)
