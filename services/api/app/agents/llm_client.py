"""Provider-neutral client and budgets for OpenAI-compatible chat APIs."""

import json
import logging
import re
import time
from collections.abc import Mapping
from typing import Any
from urllib.parse import urljoin

import httpx
from pydantic import BaseModel

from app.agents.errors import AgentBudgetExceeded, AgentConfigurationError, AgentOutputError, AgentProviderError
from app.config import settings

logger = logging.getLogger(__name__)


class OpenAICompatibleClient:
    """Small provider-neutral client for OpenAI-compatible chat completions APIs."""

    def __init__(self, base_url: str, api_key: str, model: str):
        self.base_url = base_url.rstrip("/") + "/"
        self.api_key = api_key
        self.model = model

    def generate(
        self,
        system_prompt: str,
        user_payload: Mapping[str, Any],
        schema: type[BaseModel],
        state: Mapping[str, Any],
    ) -> dict[str, Any]:
        schema_prompt = "Return exactly one JSON object conforming to this JSON Schema:\n" + json.dumps(
            schema.model_json_schema(), ensure_ascii=False, separators=(",", ":")
        )
        user_content = json.dumps(user_payload, ensure_ascii=False, separators=(",", ":"))
        input_estimate = max(1, (len(system_prompt) + len(schema_prompt) + len(user_content)) // 4)
        previous = dict(state.get("llm_usage", {}))
        calls = int(previous.get("calls", 0))
        input_tokens = int(previous.get("input_tokens", 0))
        spent = float(previous.get("estimated_cost_usd", 0.0))
        if calls >= settings.llm_max_calls_per_task:
            raise AgentBudgetExceeded("LLM call budget exhausted")
        if input_tokens + input_estimate > settings.llm_max_input_tokens_per_task:
            raise AgentBudgetExceeded("LLM input token budget exhausted")
        # (model, input price, output price). The backup is tried only when the main model is busy.
        models = [(self.model, settings.llm_input_cost_per_million_tokens, settings.llm_output_cost_per_million_tokens)]
        fallback = settings.llm_fallback_model.strip()
        if fallback and fallback != self.model:
            models.append((
                fallback,
                settings.llm_fallback_input_cost_per_million_tokens or settings.llm_input_cost_per_million_tokens,
                settings.llm_fallback_output_cost_per_million_tokens or settings.llm_output_cost_per_million_tokens,
            ))
        # Budget against the dearer model so a switch can never exceed the cost cap.
        input_cost = input_estimate * max(item[1] for item in models) / 1_000_000
        remaining = settings.llm_max_cost_usd - spent - input_cost
        output_limit = min(
            settings.llm_max_output_tokens_per_call,
            int(remaining * 1_000_000 / max(item[2] for item in models)),
        )
        if output_limit < 1:
            raise AgentBudgetExceeded("LLM cost budget exhausted")
        body = {
            "temperature": 0.1,
            "max_tokens": output_limit,
            "messages": [
                {"role": "system", "content": f"{system_prompt}\n\n{schema_prompt}"},
                {"role": "user", "content": user_content},
            ],
        }
        try:
            with httpx.Client(timeout=httpx.Timeout(90.0, connect=10.0)) as client:
                for index, (model, input_price, output_price) in enumerate(models):
                    for attempt in range(4):
                        response = client.post(
                            urljoin(self.base_url, "chat/completions"),
                            headers={"Authorization": f"Bearer {self.api_key}"},
                            json={**body, "model": model},
                        )
                        if response.status_code != 503 or attempt == 3:
                            break
                        retry_after = response.headers.get("Retry-After", "")
                        try:
                            delay = min(30.0, max(0.25, float(retry_after)))
                        except ValueError:
                            delay = 2 ** (attempt + 1)
                        time.sleep(delay)
                    busy = response.status_code == 429 or response.status_code >= 500
                    if not busy or index == len(models) - 1:
                        break
                    logger.warning("LLM model %s returned HTTP %s; trying backup model", model, response.status_code)
            if response.is_error:
                if response.status_code in {400, 401, 403, 404, 422}:
                    raise AgentConfigurationError(
                        f"LLM provider rejected the configured credentials or model (HTTP {response.status_code}); "
                        "check LLM_API_KEY, LLM_MODEL, and provider access."
                    )
                if response.status_code == 429:
                    raise AgentProviderError(
                        "The LLM provider is rate limiting requests or your quota is used up (HTTP 429). "
                        "Wait or check your provider quota, then resume this stage."
                    )
                if response.status_code >= 500:
                    raise AgentProviderError(
                        f"The LLM provider is busy or unavailable (HTTP {response.status_code}). "
                        "Wait a few minutes, then resume this stage."
                    )
                raise AgentProviderError(f"The LLM provider returned HTTP {response.status_code}. Resume this stage to retry.")
            payload = response.json()
            content = payload["choices"][0]["message"]["content"]
            response_usage = payload.get("usage") or {}
        except AgentOutputError:
            raise
        except httpx.TimeoutException as error:
            raise AgentProviderError("The LLM provider did not respond in time. Resume this stage to retry.") from error
        except httpx.TransportError as error:
            raise AgentProviderError("Could not connect to the LLM provider. Check network access and LLM_API_BASE_URL, then resume this stage.") from error
        except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError) as error:
            raise AgentOutputError("LLM API request failed or returned an invalid response") from error

        if isinstance(content, list):
            content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
        if not isinstance(content, str):
            raise AgentOutputError("LLM response did not contain text")
        content = content.strip()
        if content.startswith("```"):
            content = re.sub(r"^```(?:json)?\s*|\s*```$", "", content, flags=re.IGNORECASE)
        try:
            decoded = json.loads(content)
            result = schema.model_validate(decoded)
        except (json.JSONDecodeError, ValueError) as error:
            raise AgentOutputError(f"LLM response did not match {schema.__name__}") from error
        output = int(response_usage.get("completion_tokens", max(1, len(content) // 4)))
        actual_input = int(response_usage.get("prompt_tokens", input_estimate))
        if input_tokens + actual_input > settings.llm_max_input_tokens_per_task:
            raise AgentBudgetExceeded("LLM response exceeded the configured task input-token cap")
        if output > settings.llm_max_output_tokens_per_call:
            raise AgentBudgetExceeded("LLM response exceeded the configured per-call output-token cap")
        cost = actual_input * input_price / 1_000_000
        cost += output * output_price / 1_000_000
        if spent + cost > settings.llm_max_cost_usd:
            raise AgentBudgetExceeded("LLM response exceeded the configured task cost cap")
        return {
            **result.model_dump(mode="json"),
            "_llm_usage": {
                "calls": calls + 1,
                "input_tokens": input_tokens + actual_input,
                "output_tokens": int(previous.get("output_tokens", 0)) + output,
                "estimated_cost_usd": round(spent + cost, 8),
            },
        }
