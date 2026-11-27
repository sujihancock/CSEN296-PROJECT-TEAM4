"""Evaluation-only instrumentation around the application's real LLM clients."""
import json
import os
import time
from datetime import datetime, timezone
from unittest.mock import patch

import httpx

from app import config
from app.llm import BaseLLM, GeminiLLM, MockLLM, load_json


class BudgetExceeded(RuntimeError):
    def __init__(self, kind="logical"):
        self.kind = kind
        super().__init__(kind + " budget exhausted")


class UnexpectedMock(RuntimeError):
    pass


class SensitiveResponse(RuntimeError):
    pass


def error_class(exc):
    if isinstance(exc, BudgetExceeded):
        return "http_attempt_budget_exceeded" if exc.kind == "http_attempt" else "budget_exceeded"
    if isinstance(exc, UnexpectedMock):
        return "unintended_mock"
    if isinstance(exc, SensitiveResponse):
        return "credential_in_response"
    if isinstance(exc, httpx.TimeoutException):
        return "timeout"
    if isinstance(exc, httpx.HTTPStatusError):
        return "rate_limit" if exc.response.status_code == 429 else "http_error"
    if isinstance(exc, (ValueError, json.JSONDecodeError)):
        return "invalid_response"
    return "error"


def make_provider(provider):
    if provider == "mock":
        return MockLLM()
    if provider != "gemma":
        raise ValueError("provider must be mock or gemma")
    if not config.GEMINI_API_KEY:
        raise ValueError("Gemma requires GEMINI_API_KEY or GOOGLE_API_KEY")
    if not config.GEMINI_MODEL.strip() or not config.ORCHESTRATOR_MODEL.strip():
        raise ValueError("Both decision and orchestrator model identifiers are required")
    config.LLM_PROVIDER = "gemini"
    config.GEMINI_FALLBACK_TO_MOCK = False
    # Check the actual application factory, including its missing-key behavior.
    from app.llm import get_llm
    llm = get_llm()
    if not isinstance(llm, GeminiLLM) or not llm.has_key():
        raise ValueError("Application provider did not resolve to GeminiLLM")
    return llm


class InstrumentedLLM(BaseLLM):
    def __init__(self, delegate, provider, recorder, budget=None, http_budget=None):
        self.delegate, self.provider, self.recorder = delegate, provider, recorder
        self.budget = budget
        self.used = 0
        self.http_budget, self.http_used = http_budget, 0
        self.scenario = ""
        self.model = getattr(delegate, "model", "mock")
        self.orchestrator_model = getattr(delegate, "orchestrator_model", "mock")
        self.inputs = []

    def _call(self, stage, method, *args, **kwargs):
        model = self.model if stage in ("eligibility", "smoke_eligibility") else self.orchestrator_model
        call = {"scenario_id": self.scenario, "stage": stage, "provider": self.provider,
                "requested_model": model, "api_model_identity": None,
                "started_at": datetime.now(timezone.utc).isoformat(), "duration_seconds": 0,
                "success": False, "http_attempts": 0, "retry_count": 0,
                "http_statuses": [], "error_class": None, "mock_fallback": False}
        start = time.perf_counter()
        original_post = httpx.post

        def observed_post(*a, **kw):
            if self.http_budget is not None and self.http_used >= self.http_budget:
                raise BudgetExceeded("http_attempt")
            self.http_used += 1
            call["http_attempts"] += 1
            try:
                response = original_post(*a, **kw)
            except Exception:
                call["http_statuses"].append(None)
                raise
            call["http_statuses"].append(response.status_code)
            # Prevent an upstream response that echoes a credential from being
            # written by the application to sandbox SQLite or audit logs.
            raw = response.content.decode("utf-8", errors="replace")
            try:
                decoded = json.dumps(response.json(), ensure_ascii=False)
            except (ValueError, TypeError):
                decoded = ""
            if any(key and (key in raw or key in decoded) for key in
                   (config.GEMINI_API_KEY, os.getenv("GOOGLE_API_KEY", ""))):
                raise SensitiveResponse("credential in upstream response")
            try:
                call["api_model_identity"] = response.json().get("modelVersion") or call["api_model_identity"]
            except (ValueError, AttributeError):
                pass
            if response.status_code == 200:
                try:
                    payload = load_json(GeminiLLM.extract_text(response.json()))
                    valid = {"decomposition": lambda: isinstance(payload.get("steps"), list),
                             "routing": lambda: isinstance(payload.get("routes"), dict),
                             "eligibility": lambda: str(payload.get("action", "")).upper() in ("APPROVE", "DENY"),
                             "aggregation": lambda: isinstance(payload.get("summary"), str)}
                    if stage in valid and not valid[stage]():
                        call["invalid_response_shape"] = True
                except (ValueError, TypeError, AttributeError):
                    call["invalid_response_shape"] = True
            return response

        def forbidden_mock(*a, **kw):
            call["mock_fallback"] = True
            raise UnexpectedMock("MockLLM invoked during Gemma evaluation")

        try:
            if self.budget is not None and self.used >= self.budget:
                raise BudgetExceeded("logical")
            self.used += 1
            if stage == "eligibility":
                # These are the exact policy objects sent to the eligibility model.
                self.inputs.append({"stage": stage, "policies": args[3],
                                    "history": args[6] if len(args) > 6 else None,
                                    "documents": args[7] if len(args) > 7 else None})
            if self.provider == "gemma":
                with patch("app.llm.httpx.post", side_effect=observed_post), \
                     patch.object(MockLLM, "propose_refund_decision", forbidden_mock), \
                     patch.object(MockLLM, "decompose_task", forbidden_mock), \
                     patch.object(MockLLM, "route_subtasks", forbidden_mock), \
                     patch.object(MockLLM, "aggregate_results", forbidden_mock):
                    result = method(*args, **kwargs)
            else:
                result = method(*args, **kwargs)
            if self.provider == "gemma" and (result.get("fallback_triggered") or
                    str(result.get("model_used", "")).lower().startswith("mock")):
                call["mock_fallback"] = True
                raise UnexpectedMock("Mock result returned during Gemma evaluation")
            call["success"] = True
            call["output"] = result
            return result
        except Exception as exc:
            call["error_class"] = error_class(exc)
            raise
        finally:
            call["retry_count"] = max(0, call["http_attempts"] - 1)
            call["duration_seconds"] = round(time.perf_counter() - start, 4)
            self.recorder(call)

    def decompose_task(self, *a, **kw):
        return self._call("decomposition", self.delegate.decompose_task, *a, **kw)

    def route_subtasks(self, *a, **kw):
        return self._call("routing", self.delegate.route_subtasks, *a, **kw)

    def propose_refund_decision(self, *a, **kw):
        return self._call("eligibility", self.delegate.propose_refund_decision, *a, **kw)

    def aggregate_results(self, *a, **kw):
        return self._call("aggregation", self.delegate.aggregate_results, *a, **kw)
