"""Client for OpenAI and OpenAI-compatible LLM servers.

Implements the same tiny surface as OllamaClient so existing LLM-assisted
features can switch providers without changing their matching/alignment logic.
"""

import json
import logging
import os
import threading
import time
from typing import Any, List, Optional

import requests

from src.api.llm_settings import llm_setting_truthy

logger = logging.getLogger(__name__)

_JUDGE_MAX_TOKENS = 200
# Reasoning models count hidden reasoning in max_completion_tokens; OpenAI suggests reserving ~25k.
_REASONING_TOKEN_FLOOR = 25000
# Thinking is turned off for BookBridge's calls, as the Ollama client does with "think": false.
_REASONING_EFFORT = "none"
# Budget for one retry when a model spent its whole answer on reasoning anyway. Learn it only
# after the provider accepts the enlarged request.
_REASONING_RETRY_MAX_TOKENS = 8192


def _env_first(*keys: str, default: str = "") -> str:
    for key in keys:
        value = os.environ.get(key)
        if value is not None and str(value).strip() != "":
            return str(value).strip()
    return default


def _error_detail(response: requests.Response) -> tuple[str, str]:
    """(param, message) from an OpenAI-style error body, or empty strings."""
    try:
        error = (response.json() or {}).get("error")
    except (ValueError, AttributeError):
        return "", ""
    if not isinstance(error, dict):
        return "", str(error or "")
    return str(error.get("param") or ""), str(error.get("message") or "")


def _rejects_reasoning_effort(param: str, message: str) -> bool:
    """Whether a 400 is about reasoning_effort: named as the param, or (LiteLLM, Gemini, Azure) only in the message."""
    if param:
        return param == "reasoning_effort"
    text = message.lower()
    return (
        ("reasoning_effort" in text
         and ("unsupported parameter" in text or "does not support parameters" in text
              or "unrecognized request argument" in text))
        or ("thinking level" in text and "not supported for this model" in text)
        or "thinking is not supported for this model" in text
        or "does not support thinking" in text
    )


def _rejects_json_mode(response: requests.Response, mode: str) -> bool:
    """Recognize errors about response mode support, excluding schema and request validation."""
    param, message = _error_detail(response)
    if param.lower() not in ("", "response_format", "response_format.type"):
        return False
    message = message.lower().translate(str.maketrans("", "", "'\"`")).strip().rstrip(".")
    message = message.removeprefix("invalid parameter: ")
    for suffix in (" by this model", " for this model", " with this model"):
        message = message.removesuffix(suffix)
    return message in (
        "unsupported parameter: response_format",
        "response_format is not supported",
        f"response_format {mode} is not supported",
        f"response_format of type {mode} is not supported",
        f"unsupported response_format type: {mode}",
        f"{mode} is not supported",
    ) or (bool(param) and message == f"unsupported value: {mode}")


def _spent_on_reasoning(body: dict, choice: dict) -> bool:
    """Whether a reply that hit its length limit used tokens on reasoning."""
    details = ((body.get("usage") or {}).get("completion_tokens_details") or {})
    if (details.get("reasoning_tokens") or 0) > 0:
        return True
    message = choice.get("message") or {}
    return bool(message.get("reasoning_content") or message.get("reasoning"))


# What each model turned out to need, keyed by (base URL, model). Kept at module level, not on the
# client, because Story so far makes a new client for every build and page load: a per-client memory
# would pay for the same rejected request again each time. Reset on restart.
_MAX_COMPLETION_TOKENS = "max_completion_tokens"
_DEFAULT_TEMPERATURE = "default_temperature"
_NO_REASONING_EFFORT = "no_reasoning_effort"
_REASONING_BUDGET = "reasoning_budget"
_NO_JSON_SCHEMA = "no_json_schema"
_NO_JSON_OBJECT = "no_json_object"
_model_quirks: dict[tuple[str, str], set[str]] = {}
_model_quirks_lock = threading.Lock()


def forget_model_quirks() -> None:
    """Forget every model's learned quirks (tests; a changed server)."""
    with _model_quirks_lock:
        _model_quirks.clear()


def _provider() -> str:
    return (os.environ.get("LLM_PROVIDER") or "ollama").strip().lower()


class OpenAICompatibleClient:
    """Thin OpenAI-compatible HTTP client for chat judging and embeddings."""

    def __init__(self, provider: str = None):
        self.session = requests.Session()
        self.provider = (provider or _provider()).strip().lower()

    @property
    def base_url(self) -> str:
        if self.provider == "openai":
            return _env_first("OPENAI_BASE_URL", default="https://api.openai.com/v1").rstrip("/")
        return _env_first("LLM_BASE_URL", default="").rstrip("/")

    @property
    def api_key(self) -> str:
        if self.provider == "openai":
            return _env_first("OPENAI_API_KEY", "LLM_API_KEY", default="")
        return _env_first("LLM_API_KEY", default="")

    @property
    def embed_model(self) -> str:
        if self.provider == "openai":
            return _env_first("LLM_EMBED_MODEL", default="text-embedding-3-small")
        return _env_first("LLM_EMBED_MODEL", "OLLAMA_EMBED_MODEL", default="")

    @property
    def chat_model(self) -> str:
        if self.provider == "openai":
            return _env_first("LLM_CHAT_MODEL", default="gpt-4o-mini")
        return _env_first("LLM_CHAT_MODEL", "OLLAMA_CHAT_MODEL", default="")

    @property
    def cache_key(self) -> str:
        return f"{self.provider}|{self.base_url}|{self.embed_model}"

    def is_configured(self) -> bool:
        if not llm_setting_truthy("OLLAMA_ENABLED", "false"):
            return False
        if self.provider == "openai":
            return bool(self.base_url and self.api_key and self.embed_model and self.chat_model)
        return bool(self.base_url and self.embed_model and self.chat_model)

    def _has_quirk(self, model: str, quirk: str, base_url: Optional[str] = None) -> bool:
        with _model_quirks_lock:
            return quirk in _model_quirks.get((base_url or self.base_url, model), ())

    def _learn_quirk(self, model: str, quirk: str, base_url: Optional[str] = None) -> None:
        with _model_quirks_lock:
            _model_quirks.setdefault((base_url or self.base_url, model), set()).add(quirk)

    def _headers(self) -> dict:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def _request(self, method: str, url: str, *, timeout: int, **kwargs) -> requests.Response:
        try:
            return self.session.request(method, url, timeout=timeout, **kwargs)
        except requests.exceptions.ConnectionError:
            time.sleep(0.5)
            return self.session.request(method, url, timeout=timeout, **kwargs)

    def list_models(self) -> List[str]:
        if not self.base_url:
            return []
        try:
            r = self._request("GET", f"{self.base_url}/models", headers=self._headers(), timeout=10)
            if r.status_code != 200:
                return []
            data = r.json() or {}
            models = data.get("data")
            if not isinstance(models, list):
                return []
            return [m.get("id", "") for m in models if isinstance(m, dict) and m.get("id")]
        except Exception as e:
            logger.warning(f"OpenAI-compatible list_models failed: {e}", exc_info=True)
            return []

    def embed(self, texts: List[str]) -> Optional[List[List[float]]]:
        if not self.is_configured() or not texts:
            return None
        try:
            payload = {"model": self.embed_model, "input": texts}
            r = self._request(
                "POST",
                f"{self.base_url}/embeddings",
                json=payload,
                headers=self._headers(),
                timeout=60,
            )
            if r.status_code != 200:
                logger.warning(f"OpenAI-compatible /embeddings returned {r.status_code}")
                return None
            rows = (r.json() or {}).get("data")
            if not isinstance(rows, list) or len(rows) != len(texts):
                logger.warning("OpenAI-compatible /embeddings returned unexpected payload shape")
                return None
            rows = sorted(rows, key=lambda row: row.get("index", 0) if isinstance(row, dict) else 0)
            vectors = [row.get("embedding") for row in rows if isinstance(row, dict)]
            if len(vectors) == len(texts) and all(isinstance(vec, list) for vec in vectors):
                return vectors
            logger.warning("OpenAI-compatible /embeddings returned missing embeddings")
            return None
        except Exception as e:
            logger.warning(f"OpenAI-compatible /embeddings failed: {e}", exc_info=True)
            return None

    def embed_one(self, text: str) -> Optional[List[float]]:
        vectors = self.embed([text])
        if vectors and len(vectors) == 1:
            return vectors[0]
        return None

    def _chat_payload(self, prompt: str, schema: Optional[dict], use_json_object: bool,
                      model: Optional[str] = None, max_tokens: int = _JUDGE_MAX_TOKENS,
                      temperature: float = 0, base_url: Optional[str] = None) -> dict:
        model = model or self.chat_model
        payload = {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "stream": False,
        }
        if not self._has_quirk(model, _DEFAULT_TEMPERATURE, base_url):
            payload["temperature"] = temperature
        if not self._has_quirk(model, _NO_REASONING_EFFORT, base_url):
            payload["reasoning_effort"] = _REASONING_EFFORT
        if self._has_quirk(model, _REASONING_BUDGET, base_url):
            max_tokens = max(max_tokens, _REASONING_RETRY_MAX_TOKENS)
        if self._has_quirk(model, _MAX_COMPLETION_TOKENS, base_url):
            payload["max_completion_tokens"] = max(max_tokens, _REASONING_TOKEN_FLOOR)
        else:
            payload["max_tokens"] = max_tokens
        if schema:
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": "bookbridge_judge",
                    "schema": schema,
                    "strict": False,
                },
            }
        elif use_json_object:
            payload["response_format"] = {"type": "json_object"}
        return payload

    def _post_chat(self, prompt: str, schema: Optional[dict], use_json_object: bool, *,
                   base_url: str, headers: dict, timeout: int = 120,
                   **payload_options: Any) -> tuple[requests.Response, int]:
        model = payload_options.get("model") or self.chat_model
        for _attempt in range(4):
            request_payload = self._chat_payload(prompt, schema, use_json_object, base_url=base_url,
                                                 **payload_options)
            sent_budget = request_payload.get("max_completion_tokens", request_payload.get("max_tokens", 0))
            r = self._request(
                "POST",
                f"{base_url}/chat/completions",
                json=request_payload,
                headers=headers,
                timeout=timeout,
            )
            if r.status_code != 400:
                return r, sent_budget
            # Reasoning models reject max_tokens and non-default temperature, one parameter per 400.
            param, message = _error_detail(r)
            # A value above the provider's cap does not mean max_tokens itself is unsupported.
            if (param == "max_tokens" and "max_tokens" in request_payload
                    and (not message or any(hint in message.lower() for hint in (
                        "unsupported", "not supported", "does not support", "unrecognized",
                    )))):
                self._learn_quirk(model, _MAX_COMPLETION_TOKENS, base_url)
                logger.info(f"OpenAI-compatible model {model} rejected max_tokens; retrying with max_completion_tokens")
            elif param == "temperature" and "temperature" in request_payload:
                self._learn_quirk(model, _DEFAULT_TEMPERATURE, base_url)
                logger.info(f"OpenAI-compatible model {model} rejected temperature; retrying with its default")
            elif ("reasoning_effort" in request_payload
                  and _rejects_reasoning_effort(param, message)):
                self._learn_quirk(model, _NO_REASONING_EFFORT, base_url)
                logger.info(f"OpenAI-compatible model {model} rejected reasoning_effort; retrying without it")
            else:
                return r, sent_budget
        return r, sent_budget

    def _post_chat_with_json_fallback(self, prompt: str, schema: Optional[dict], *, base_url: str,
                                      headers: dict, **payload_options: Any
                                      ) -> tuple[requests.Response, int, Optional[dict], bool]:
        """Post a chat request, stepping down from JSON schema to JSON object mode to prompt-only JSON on a 400.

        A mode is skipped for that model on that server once a plainer request succeeds and the
        error identifies the mode as unsupported. Returns the response, its token budget, and
        the schema and JSON-mode flag of the request that produced it.
        """
        model = payload_options.get("model") or self.chat_model
        steps: list[tuple[Optional[dict], bool, Optional[str]]] = []
        if schema and not self._has_quirk(model, _NO_JSON_SCHEMA, base_url):
            steps.append((schema, False, _NO_JSON_SCHEMA))
        if not self._has_quirk(model, _NO_JSON_OBJECT, base_url):
            steps.append((None, True, _NO_JSON_OBJECT))
        steps.append((None, False, None))
        rejected = []
        for step_schema, use_json_object, quirk in steps:
            r, sent_budget = self._post_chat(prompt, step_schema, use_json_object,
                                             base_url=base_url, headers=headers, **payload_options)
            if r.status_code != 400 or quirk is None:
                break
            response_type = "json_schema" if quirk == _NO_JSON_SCHEMA else "json_object"
            if _rejects_json_mode(r, response_type):
                rejected.append(quirk)
            if quirk == _NO_JSON_SCHEMA:
                logger.info(f"OpenAI-compatible server rejected JSON schema; falling back to JSON object mode (model={model})")
            else:
                logger.info(f"OpenAI-compatible server rejected JSON object mode; falling back to prompt-only JSON (model={model})")
        if r.status_code == 200:
            for quirk in rejected:
                self._learn_quirk(model, quirk, base_url)
        return r, sent_budget, step_schema, use_json_object

    def _retry_if_reasoning_used_the_budget(self, r: requests.Response, prompt: str, schema: Optional[dict],
                                            use_json_object: bool, sent_budget: int,
                                            base_url: str, headers: dict,
                                            **payload_options: Any) -> requests.Response:
        """Ask once more with a larger budget when reasoning used up a reply's max_tokens.

        A model that thinks despite reasoning_effort "none" (or that rejected it) can spend
        every token reasoning and return no answer. Keep the larger budget for that model
        only after the provider accepts the retry.
        """
        if r.status_code != 200:
            return r
        model = payload_options.get("model") or self.chat_model
        body = r.json() or {}
        choice = (body.get("choices") or [{}])[0]
        if choice.get("finish_reason") != "length" or not _spent_on_reasoning(body, choice):
            return r
        if sent_budget >= _REASONING_RETRY_MAX_TOKENS:
            return r
        retry_options = {**payload_options, "max_tokens": _REASONING_RETRY_MAX_TOKENS}
        logger.info(f"OpenAI-compatible model {model} used its response length on reasoning; "
                    f"retrying with up to {_REASONING_RETRY_MAX_TOKENS} tokens")
        retry, _retry_budget = self._post_chat(prompt, schema, use_json_object,
                                               base_url=base_url, headers=headers, **retry_options)
        retry_body = (retry.json() or {}) if retry.status_code == 200 else {}
        retry_choices = retry_body.get("choices") or []
        retry_choice = retry_choices[0] if retry_choices else {}
        retry_content = ((retry_choice.get("message") or {}).get("content") or "").strip()
        if (retry.status_code == 200 and retry_choice.get("finish_reason") != "length"
                and retry_content):
            self._learn_quirk(model, _REASONING_BUDGET, base_url)
            return retry
        logger.info(f"OpenAI-compatible model {model} did not complete with the larger reasoning budget; "
                    "keeping its prior budget")
        return r

    def recap_json(self, prompt: str, model: str, num_predict: int = 2000) -> Optional[dict]:
        """Long-form JSON answer for story recaps, or None.

        Gated by the caller (``story_recap.recap_enabled``), not by ``is_configured``,
        which also needs an embedding model that recaps don't use.
        """
        base_url = self.base_url
        headers = self._headers()
        model = model or self.chat_model
        if not base_url or not prompt:
            return None
        options = {"model": model, "max_tokens": num_predict, "temperature": 0.2, "timeout": 900}
        try:
            r, sent_budget, _schema, use_json_object = self._post_chat_with_json_fallback(
                prompt, None, base_url=base_url, headers=headers, **options)
            r = self._retry_if_reasoning_used_the_budget(r, prompt, None, use_json_object,
                                                         sent_budget, base_url, headers, **options)
            if r.status_code != 200:
                logger.warning(f"OpenAI-compatible recap /chat/completions returned {r.status_code}: {_error_detail(r)[1]}")
                return None
            choice = ((r.json() or {}).get("choices") or [{}])[0]
            if choice.get("finish_reason") == "length":
                logger.warning("OpenAI-compatible recap /chat/completions reached its response length limit")
                return None
            parsed = json.loads((choice.get("message") or {}).get("content") or "null")
            return parsed if isinstance(parsed, dict) else None
        except Exception as e:
            logger.warning(f"OpenAI-compatible recap failed: {e}", exc_info=True)
            return None

    def judge(self, prompt: str, schema: Optional[dict] = None) -> Optional[dict]:
        if not self.is_configured() or not prompt:
            return None
        base_url = self.base_url
        headers = self._headers()
        model = self.chat_model
        try:
            r, sent_budget, sent_schema, use_json_object = self._post_chat_with_json_fallback(
                prompt, schema, base_url=base_url, headers=headers, model=model)
            r = self._retry_if_reasoning_used_the_budget(
                r, prompt, sent_schema, use_json_object, sent_budget, base_url, headers, model=model)
            if r.status_code != 200:
                logger.warning(f"OpenAI-compatible /chat/completions returned {r.status_code}: {_error_detail(r)[1]}")
                return None
            choices = (r.json() or {}).get("choices") or []
            if not choices:
                return None
            content = ((choices[0].get("message") or {}).get("content") or "").strip()
            if not content:
                return None
            parsed = json.loads(content)
            if isinstance(parsed, dict):
                return parsed
            logger.warning("OpenAI-compatible judge returned non-object JSON")
            return None
        except Exception as e:
            logger.warning(f"OpenAI-compatible judge failed: {e}", exc_info=True)
            return None
