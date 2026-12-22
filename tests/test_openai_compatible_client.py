import os
import unittest
from unittest.mock import MagicMock

from src.api.llm_client import create_llm_client
from src.api.ollama_client import OllamaClient
from src.api.openai_compatible_client import OpenAICompatibleClient, forget_model_quirks


class _FakeResp:
    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self._payload = payload or {}

    def json(self):
        return self._payload


class _EnvGuard(unittest.TestCase):
    KEYS = [
        "OLLAMA_ENABLED",
        "LLM_PROVIDER", "LLM_BASE_URL", "LLM_API_KEY",
        "LLM_EMBED_MODEL", "LLM_CHAT_MODEL",
        "OPENAI_API_KEY", "OPENAI_BASE_URL",
    ]

    def setUp(self):
        self._saved = {k: os.environ.get(k) for k in self.KEYS}
        for key in self.KEYS:
            os.environ.pop(key, None)

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


class TestOpenAICompatibleClient(_EnvGuard):
    def setUp(self):
        super().setUp()
        forget_model_quirks()
        self.addCleanup(forget_model_quirks)

    def _local_client(self):
        os.environ["LLM_PROVIDER"] = "openai_compatible"
        os.environ["OLLAMA_ENABLED"] = "true"
        os.environ["LLM_BASE_URL"] = "http://llama:8080/v1"
        os.environ["LLM_EMBED_MODEL"] = "embed"
        os.environ["LLM_CHAT_MODEL"] = "chat"
        return OpenAICompatibleClient()

    def test_configured_states_and_auth(self):
        client = self._local_client()
        self.assertTrue(client.is_configured())
        self.assertNotIn("Authorization", client._headers())

        os.environ["LLM_API_KEY"] = "secret"
        self.assertEqual(client._headers()["Authorization"], "Bearer secret")

        os.environ.pop("LLM_API_KEY", None)
        cloud = OpenAICompatibleClient(provider="openai")
        self.assertFalse(cloud.is_configured())
        os.environ["OLLAMA_ENABLED"] = "true"
        os.environ["OPENAI_API_KEY"] = "sk-test"
        self.assertTrue(cloud.is_configured())

    def test_list_models_parses_ids(self):
        client = self._local_client()
        client.session = MagicMock()
        client.session.request.return_value = _FakeResp(200, {"data": [{"id": "chat"}, {"id": "embed"}]})
        self.assertEqual(client.list_models(), ["chat", "embed"])
        self.assertIn("/models", client.session.request.call_args.args[1])

    def test_embed_parses_batch_in_index_order(self):
        client = self._local_client()
        client.session = MagicMock()
        client.session.request.return_value = _FakeResp(
            200,
            {
                "data": [
                    {"index": 1, "embedding": [0.3, 0.4]},
                    {"index": 0, "embedding": [0.1, 0.2]},
                ]
            },
        )
        self.assertEqual(client.embed(["a", "b"]), [[0.1, 0.2], [0.3, 0.4]])
        payload = client.session.request.call_args.kwargs["json"]
        self.assertEqual(payload["model"], "embed")
        self.assertEqual(payload["input"], ["a", "b"])

    def test_judge_parses_chat_json(self):
        client = self._local_client()
        client.session = MagicMock()
        client.session.request.return_value = _FakeResp(
            200,
            {"choices": [{"message": {"content": '{"choice": 1, "confidence": 90}'}}]},
        )
        self.assertEqual(client.judge("Respond ONLY with JSON"), {"choice": 1, "confidence": 90})
        payload = client.session.request.call_args.kwargs["json"]
        self.assertEqual(payload["response_format"]["type"], "json_object")

    def test_schema_400_falls_back_to_json_object(self):
        client = self._local_client()
        client.session = MagicMock()
        client.session.request.side_effect = [
            _FakeResp(400, {"error": {
                "param": "response_format",
                "message": "Invalid parameter: 'response_format' of type 'json_schema' is not supported with this model.",
            }}),
            _FakeResp(200, {"choices": [{"message": {"content": '{"choice": 2}'}}]}),
        ]
        result = client.judge("JSON please", schema={"type": "object"})
        self.assertEqual(result, {"choice": 2})
        self.assertTrue(client._has_quirk("chat", "no_json_schema"))
        self.assertFalse(client._has_quirk("chat", "no_json_object"))
        payload = client.session.request.call_args.kwargs["json"]
        self.assertEqual(payload["response_format"]["type"], "json_object")

    def test_chat_turns_reasoning_off(self):
        client = self._local_client()
        payload = client._chat_payload("JSON please", None, True)
        self.assertEqual(payload["reasoning_effort"], "none")
        self.assertEqual(payload["max_tokens"], 200)

    def test_rejected_reasoning_effort_is_dropped_for_that_model_only(self):
        """OpenAI names the param; LiteLLM without drop_params names it only in the message."""
        for error in (
            {"param": "reasoning_effort",
             "message": "Unsupported parameter: 'reasoning_effort' is not supported with this model."},
            {"param": None,
             "message": "litellm.UnsupportedParamsError: openai does not support parameters: "
                        "['reasoning_effort'], for model=chat."},
        ):
            with self.subTest(message=error["message"]):
                forget_model_quirks()
                client = self._local_client()
                client.session = MagicMock()
                client.session.request.side_effect = [
                    _FakeResp(400, {"error": error}),
                    _FakeResp(200, {"choices": [{"message": {"content": '{"choice": 3}'}}]}),
                ]
                self.assertEqual(client.judge("JSON please", schema={"type": "object"}), {"choice": 3})
                payload = client.session.request.call_args.kwargs["json"]
                self.assertNotIn("reasoning_effort", payload)
                self.assertEqual(payload["response_format"]["type"], "json_schema",
                                 "a reasoning_effort 400 is not mistaken for a schema rejection")
                self.assertFalse(client._has_quirk("chat", "no_json_schema"))
                other = client._chat_payload("Same book?", None, True, model="other")
                self.assertEqual(other["reasoning_effort"], "none")

    def test_reasoning_effort_message_fallback_is_specific_and_respects_other_params(self):
        for message in (
            "litellm.UnsupportedParamsError: does not support parameters: ['reasoning_effort']",
            "Unsupported parameter: 'reasoning_effort'",
            "Unrecognized request argument supplied: reasoning_effort",
            "Thinking level 'none' is not supported for this model",
            "Thinking is not supported for this model",
            "model chat does not support thinking",
        ):
            with self.subTest(message=message):
                forget_model_quirks()
                client = self._local_client()
                client.session = MagicMock()
                client.session.request.side_effect = [
                    _FakeResp(400, {"error": {"param": None, "message": message}}),
                    _FakeResp(200, {"choices": [{"message": {"content": '{"choice": 1}'}}]}),
                ]
                self.assertEqual(client.judge("JSON please"), {"choice": 1})
                self.assertNotIn("reasoning_effort", client.session.request.call_args.kwargs["json"])

        forget_model_quirks()
        client = self._local_client()
        client.session = MagicMock()
        client.session.request.side_effect = [
            _FakeResp(400, {"error": {"param": "response_format", "message": "Thinking is not supported for this model"}}),
            _FakeResp(200, {"choices": [{"message": {"content": '{"choice": 1}'}}]}),
        ]
        self.assertEqual(client.judge("JSON please"), {"choice": 1})
        self.assertEqual(client.session.request.call_args_list[1].kwargs["json"]["reasoning_effort"], "none")

    def test_concurrent_learned_parameter_rejection_adapts_the_payload_already_sent(self):
        for param, expected in (("max_tokens", "max_completion_tokens"),
                                ("temperature", None), ("reasoning_effort", None)):
            with self.subTest(param=param):
                forget_model_quirks()
                client = self._local_client()
                client.session = MagicMock()
                sent = []

                def request(_method, _url, *, json, **_kwargs):
                    sent.append(json)
                    if len(sent) == 1:
                        # Another request learns the rejection while this request is in flight.
                        from src.api.openai_compatible_client import (
                            _DEFAULT_TEMPERATURE, _MAX_COMPLETION_TOKENS, _NO_REASONING_EFFORT,
                        )
                        quirk = {"max_tokens": _MAX_COMPLETION_TOKENS,
                                 "temperature": _DEFAULT_TEMPERATURE,
                                 "reasoning_effort": _NO_REASONING_EFFORT}[param]
                        client._learn_quirk("chat", quirk)
                        return _FakeResp(400, {"error": {"param": param, "message": "unsupported"}})
                    return _FakeResp(200, {"choices": [{"message": {"content": '{"choice": 1}'}}]})

                client.session.request.side_effect = request
                self.assertEqual(client.judge("JSON please", schema={"type": "object"}), {"choice": 1})
                self.assertEqual(len(sent), 2)
                self.assertEqual(sent[1]["response_format"]["type"], "json_schema")
                if expected:
                    self.assertIn(expected, sent[1])
                    self.assertNotIn("max_tokens", sent[1])
                else:
                    self.assertNotIn(param, sent[1])

    def test_judge_retries_once_with_a_larger_budget_when_reasoning_used_it_up(self):
        client = self._local_client()
        client.session = MagicMock()
        client.session.request.side_effect = [
            _FakeResp(200, {
                "choices": [{"finish_reason": "length", "message": {"content": "", "reasoning_content": "Hmm"}}],
                "usage": {"completion_tokens": 200},
            }),
            _FakeResp(200, {"choices": [{"finish_reason": "stop", "message": {"content": '{"choice": 1}'}}]}),
        ]
        self.assertEqual(client.judge("JSON please"), {"choice": 1})
        self.assertEqual(client.session.request.call_count, 2)
        self.assertEqual(client.session.request.call_args.kwargs["json"]["max_tokens"], 8192)
        self.assertEqual(client._chat_payload("Next", None, True)["max_tokens"], 8192,
                         "the model keeps the larger budget")

    def test_length_without_reasoning_is_not_retried(self):
        client = self._local_client()
        client.session = MagicMock()
        client.session.request.return_value = _FakeResp(200, {
            "choices": [{"finish_reason": "length", "message": {"content": '{"choice": 1}'}}],
            "usage": {"completion_tokens_details": {"reasoning_tokens": 0}},
        })
        self.assertEqual(client.judge("JSON please"), {"choice": 1})
        self.assertEqual(client.session.request.call_count, 1)

    def test_failed_or_redundant_reasoning_budget_retry_is_not_cached(self):
        from src.api.openai_compatible_client import _MAX_COMPLETION_TOKENS
        forget_model_quirks()
        client = self._local_client()
        client.session = MagicMock()
        client.session.request.side_effect = [
            _FakeResp(200, {"choices": [{"finish_reason": "length", "message": {"reasoning": "Hmm"}}]}),
            _FakeResp(400, {"error": {"param": "max_tokens",
                                      "message": "max_tokens is too large: 8192. Maximum output is 4096 tokens."}}),
            _FakeResp(200, {"choices": [{"finish_reason": "stop", "message": {"content": '{"choice": 2}'}}]}),
        ]
        self.assertIsNone(client.judge("JSON please"))
        self.assertFalse(client._has_quirk("chat", "no_json_object"), "a retry cap error is not JSON-mode rejection")
        self.assertEqual(client.recap_json("JSON", "chat"), {"choice": 2})
        self.assertEqual(client.session.request.call_count, 3)
        self.assertEqual(client.session.request.call_args_list[1].kwargs["json"]["max_tokens"], 8192)
        self.assertEqual(client.session.request.call_args_list[2].kwargs["json"]["max_tokens"], 2000)
        self.assertFalse(client._has_quirk("chat", "reasoning_budget"))
        self.assertFalse(client._has_quirk("chat", _MAX_COMPLETION_TOKENS))
        self.assertFalse(client._has_quirk("chat", "no_json_object"))

        forget_model_quirks()
        client = self._local_client()
        client.session = MagicMock()
        truncated = _FakeResp(200, {"choices": [{"finish_reason": "length", "message": {"reasoning": "Hmm"}}]})
        client.session.request.return_value = truncated
        self.assertIsNone(client.recap_json("JSON", "chat", num_predict=8192))
        self.assertEqual(client.session.request.call_count, 1, "do not resend an already-large budget")
        self.assertFalse(client._has_quirk("chat", "reasoning_budget"))

        forget_model_quirks()
        client = OpenAICompatibleClient(provider="openai")
        client._learn_quirk("gpt-model", _MAX_COMPLETION_TOKENS, client.base_url)
        client.session = MagicMock()
        client.session.request.return_value = truncated
        self.assertIsNone(client.recap_json("JSON", "gpt-model", num_predict=2000))
        self.assertEqual(client.session.request.call_count, 1, "the OpenAI token floor already exceeds the retry budget")
        self.assertFalse(client._has_quirk("gpt-model", "reasoning_budget"))

    def test_incomplete_success_status_retry_does_not_cache_the_larger_budget(self):
        forget_model_quirks()
        client = self._local_client()
        client.session = MagicMock()
        client.session.request.side_effect = [
            _FakeResp(200, {"choices": [{"finish_reason": "length", "message": {"reasoning": "Hmm"}}]}),
            _FakeResp(200, {"choices": [{"finish_reason": "length", "message": {"content": ""}}]}),
        ]
        self.assertIsNone(client.judge("JSON please"))
        self.assertFalse(client._has_quirk("chat", "reasoning_budget"))
        self.assertEqual(client.session.request.call_count, 2)

    def test_inflight_small_budget_still_gets_its_own_retry_after_concurrent_learning(self):
        from src.api.openai_compatible_client import _REASONING_BUDGET
        forget_model_quirks()
        client = self._local_client()
        truncated = _FakeResp(200, {
            "choices": [{"finish_reason": "length", "message": {"reasoning": "Hmm"}}]})
        client._learn_quirk("chat", _REASONING_BUDGET)
        client.session = MagicMock()
        client.session.request.return_value = _FakeResp(
            200, {"choices": [{"finish_reason": "stop", "message": {"content": '{"choice": 1}'}}]})
        result = client._retry_if_reasoning_used_the_budget(
            truncated, "JSON", None, True, 200, "http://llama:8080/v1", {},
            model="chat", max_tokens=200)
        self.assertEqual(result.json()["choices"][0]["message"]["content"], '{"choice": 1}')
        self.assertEqual(client.session.request.call_count, 1)
        self.assertEqual(client.session.request.call_args.kwargs["json"]["max_tokens"], 8192)

    def test_inflight_settings_change_keeps_retry_on_original_endpoint(self):
        forget_model_quirks()
        client = self._local_client()
        replies = [
            _FakeResp(400, {"error": {"param": "reasoning_effort", "message": "unsupported"}}),
            _FakeResp(200, {"choices": [{"message": {"content": '{"summary": "old"}'}}]}),
            _FakeResp(200, {"choices": [{"message": {"content": '{"summary": "new"}'}}]}),
        ]
        urls = []
        payloads = []

        def request(_method, url, *, json, **_kwargs):
            urls.append(url)
            payloads.append(json)
            if len(urls) == 1:
                os.environ["LLM_BASE_URL"] = "http://new.test/v1"
            return replies.pop(0)

        client._request = request
        self.assertEqual(client.recap_json("Part", "chat"), {"summary": "old"})
        self.assertEqual(client.recap_json("Next", "chat"), {"summary": "new"})
        self.assertEqual(urls, ["http://llama:8080/v1/chat/completions"] * 2
                         + ["http://new.test/v1/chat/completions"])
        self.assertEqual(payloads[0]["reasoning_effort"], "none")
        self.assertNotIn("reasoning_effort", payloads[1])
        self.assertEqual(payloads[2]["reasoning_effort"], "none")

    def test_rejected_json_modes_are_shared_by_every_client_for_that_model(self):
        """Story so far makes a new client per build; a server without JSON mode is asked once."""
        forget_model_quirks()
        client = self._local_client()
        client.session = MagicMock()
        client.session.request.side_effect = [
            _FakeResp(400, {"error": {"message": "response_format json_schema is not supported"}}),
            _FakeResp(400, {"error": {"message": "response_format json_object is not supported"}}),
            _FakeResp(200, {"choices": [{"message": {"content": '{"choice": 1}'}}]}),
        ]
        self.assertEqual(client.judge("JSON please", schema={"type": "object"}), {"choice": 1})
        formats = [c.kwargs["json"].get("response_format", {}).get("type")
                   for c in client.session.request.call_args_list]
        self.assertEqual(formats, ["json_schema", "json_object", None])

        later = self._local_client()
        later.session = MagicMock()
        later.session.request.return_value = _FakeResp(
            200, {"choices": [{"message": {"content": '{"summary": "Ada left."}'}}]})
        self.assertEqual(later.recap_json("JSON please", "chat"), {"summary": "Ada left."})
        self.assertEqual(later.judge("JSON please", schema={"type": "object"}), {"summary": "Ada left."})
        self.assertEqual(later.session.request.call_count, 2, "no rejected request is repeated")
        for call in later.session.request.call_args_list:
            self.assertNotIn("response_format", call.kwargs["json"])

        other = self._local_client()
        other.session = MagicMock()
        other.session.request.return_value = _FakeResp(200, {"choices": [{"message": {"content": "{}"}}]})
        other.recap_json("JSON please", "other-model")
        self.assertEqual(other.session.request.call_args.kwargs["json"]["response_format"],
                         {"type": "json_object"}, "other models keep JSON mode")

    def test_json_schema_rejection_alone_keeps_json_object_mode(self):
        forget_model_quirks()
        client = self._local_client()
        client.session = MagicMock()
        client.session.request.side_effect = [
            _FakeResp(400, {"error": {"message": "response_format json_schema is not supported"}}),
            _FakeResp(200, {"choices": [{"message": {"content": '{"choice": 2}'}}]}),
            _FakeResp(200, {"choices": [{"message": {"content": '{"choice": 3}'}}]}),
        ]
        self.assertEqual(client.judge("JSON please", schema={"type": "object"}), {"choice": 2})
        later = self._local_client()
        later.session = client.session
        self.assertEqual(later.judge("JSON please", schema={"type": "object"}), {"choice": 3})
        self.assertEqual(client.session.request.call_count, 3, "the later client skips JSON schema")
        self.assertEqual(client.session.request.call_args.kwargs["json"]["response_format"],
                         {"type": "json_object"})

    def test_schema_validation_error_does_not_disable_other_schemas(self):
        from src.services.llm_matching import CRAFT_SCHEMA, JUDGE_SCHEMA

        client = self._local_client()
        client.session = MagicMock()
        client.session.request.side_effect = [
            _FakeResp(400, {"error": {
                "param": "response_format",
                "message": "Invalid schema for response_format 'bookbridge_judge': minimum is not supported.",
            }}),
            _FakeResp(200, {"choices": [{"message": {"content": '{"choice": 1}'}}]}),
            _FakeResp(200, {"choices": [{"message": {"content": '{"title": "Dune"}'}}]}),
        ]
        self.assertEqual(client.judge("Choose a match using JSON", schema=JUDGE_SCHEMA), {"choice": 1})
        self.assertEqual(client.session.request.call_args.kwargs["json"]["response_format"]["type"], "json_object")

        later = self._local_client()
        later.session = client.session
        self.assertEqual(later.judge("Clean the title using JSON", schema=CRAFT_SCHEMA), {"title": "Dune"})
        self.assertEqual(later.session.request.call_args.kwargs["json"]["response_format"]["type"], "json_schema")

    def test_request_validation_error_does_not_disable_json_object_mode(self):
        client = self._local_client()
        client.session = MagicMock()
        client.session.request.side_effect = [
            _FakeResp(400, {"error": {"param": "messages", "message": "Invalid request for JSON mode"}}),
            _FakeResp(200, {"choices": [{"message": {"content": '{"summary": "Ada left."}'}}]}),
            _FakeResp(200, {"choices": [{"message": {"content": '{"choice": 1}'}}]}),
        ]
        self.assertEqual(client.recap_json("Write a recap in JSON", "chat"), {"summary": "Ada left."})
        self.assertNotIn("response_format", client.session.request.call_args.kwargs["json"])

        later = self._local_client()
        later.session = client.session
        self.assertEqual(later.judge("Choose a match using JSON"), {"choice": 1})
        self.assertEqual(later.session.request.call_args.kwargs["json"]["response_format"]["type"], "json_object")

    def test_a_400_that_every_json_mode_gets_does_not_turn_json_mode_off(self):
        """A prompt the server refuses for another reason fails each step; that proves nothing about JSON mode."""
        forget_model_quirks()
        too_long = _FakeResp(400, {"error": {"message": "This model's maximum context length is 8192 tokens."}})
        client = self._local_client()
        client.session = MagicMock()
        client.session.request.return_value = too_long
        self.assertIsNone(client.judge("A very long prompt", schema={"type": "object"}))
        self.assertIsNone(client.recap_json("A very long prompt", "chat"))
        self.assertEqual(client.session.request.call_count, 5)
        self.assertFalse(client._has_quirk("chat", "no_json_schema"))
        self.assertFalse(client._has_quirk("chat", "no_json_object"))

        client.session.request.return_value = _FakeResp(
            200, {"choices": [{"message": {"content": '{"choice": 1}'}}]})
        self.assertEqual(client.judge("Short", schema={"type": "object"}), {"choice": 1})
        self.assertEqual(client.session.request.call_args.kwargs["json"]["response_format"]["type"],
                         "json_schema")

    def test_bad_payload_and_network_errors_return_none(self):
        client = self._local_client()
        client.session = MagicMock()
        client.session.request.return_value = _FakeResp(200, {"data": []})
        self.assertIsNone(client.embed(["a"]))

        client.session.request.side_effect = RuntimeError("boom")
        self.assertIsNone(client.judge("JSON please"))


class TestLLMFactory(_EnvGuard):
    def test_factory_defaults_to_ollama(self):
        self.assertIsInstance(create_llm_client(), OllamaClient)

    def test_factory_selects_openai_compatible_aliases(self):
        os.environ["LLM_PROVIDER"] = "llama-swap"
        self.assertIsInstance(create_llm_client(), OpenAICompatibleClient)

    def test_factory_selects_openai_compatible_as_settings_saves_it(self):
        os.environ["LLM_PROVIDER"] = "openai_compatible"
        client = create_llm_client()
        self.assertIsInstance(client, OpenAICompatibleClient)
        self.assertEqual(client.provider, "openai_compatible")

    def test_factory_selects_openai(self):
        os.environ["LLM_PROVIDER"] = "openai"
        client = create_llm_client()
        self.assertIsInstance(client, OpenAICompatibleClient)
        self.assertEqual(client.provider, "openai")


if __name__ == "__main__":
    unittest.main()
