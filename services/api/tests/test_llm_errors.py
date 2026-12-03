import json
import sys
import unittest
from pathlib import Path
from unittest import mock

import httpx
from pydantic import BaseModel

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import _isolate  # noqa: E402,F401  (must precede app imports)

from app.agents import llm_client  # noqa: E402
from app.agents.errors import AgentProviderError  # noqa: E402


class _Schema(BaseModel):
    a: int


class ProviderErrorMessageTests(unittest.TestCase):
    def _message(self, handler):
        real_client = httpx.Client
        fake = lambda **kwargs: real_client(transport=httpx.MockTransport(handler))  # noqa: E731
        client = llm_client.OpenAICompatibleClient("https://llm.test/v1", "k", "m")
        with mock.patch.object(llm_client.httpx, "Client", fake), mock.patch.object(llm_client.time, "sleep"), \
                mock.patch.object(llm_client.settings, "llm_input_cost_per_million_tokens", 1.0), \
                mock.patch.object(llm_client.settings, "llm_output_cost_per_million_tokens", 1.0):
            with self.assertRaises(AgentProviderError) as raised:
                client.generate("s", {}, _Schema, {})
        return str(raised.exception)

    def test_busy_provider(self):
        self.assertIn("busy or unavailable (HTTP 503)", self._message(lambda r: httpx.Response(503)))

    def test_rate_limit(self):
        self.assertIn("HTTP 429", self._message(lambda r: httpx.Response(429)))

    def test_backup_model_used_when_main_is_busy(self):
        seen = []

        def handler(request):
            model = json.loads(request.content)["model"]
            seen.append(model)
            if model == "m":
                return httpx.Response(503)
            return httpx.Response(200, json={"choices": [{"message": {"content": '{"a": 1}'}}], "usage": {"prompt_tokens": 1000, "completion_tokens": 1000}})

        real_client = httpx.Client
        fake = lambda **kwargs: real_client(transport=httpx.MockTransport(handler))  # noqa: E731
        with mock.patch.object(llm_client.httpx, "Client", fake), mock.patch.object(llm_client.time, "sleep"), \
                mock.patch.multiple(llm_client.settings, llm_input_cost_per_million_tokens=1.0, llm_output_cost_per_million_tokens=1.0,
                                    llm_fallback_model="backup", llm_fallback_input_cost_per_million_tokens=2.0,
                                    llm_fallback_output_cost_per_million_tokens=4.0):
            result = llm_client.OpenAICompatibleClient("https://llm.test/v1", "k", "m").generate("s", {}, _Schema, {})
        self.assertEqual(seen, ["m"] * 4 + ["backup"])
        self.assertEqual(result["a"], 1)
        self.assertAlmostEqual(result["_llm_usage"]["estimated_cost_usd"], 0.006)

    def test_timeout(self):
        def handler(request):
            raise httpx.ReadTimeout("slow", request=request)

        self.assertIn("did not respond in time", self._message(handler))


if __name__ == "__main__":
    unittest.main()
