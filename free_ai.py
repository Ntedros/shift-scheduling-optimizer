"""Free AI providers (Cerebras, Google Gemini and Groq) through their OpenAI-compatible APIs.

Both use the same schedule tools and safety rules as the Claude version. Free plans have tight
per-minute limits, so this keeps prompts small, trims tool results harder, and if one model is
rate limited it tries a second model (which has its own limit) once before giving up with a
plain message. Keys are only sent in the Authorization header and never appear in messages.
"""

from __future__ import annotations

import contextlib
import json
import time

import httpx

from assistant import (
    MAX_QUESTION_CHARS,
    MAX_STEPS,
    TOOLS,
    AIError,
    ScheduleTools,
    clean_history,
    system_prompt,
)
from roster import Problem

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
DEFAULT_GROQ_MODEL = "openai/gpt-oss-120b"
FALLBACK_GROQ_MODEL = "openai/gpt-oss-20b"
CEREBRAS_URL = "https://api.cerebras.ai/v1/chat/completions"
DEFAULT_CEREBRAS_MODEL = "gpt-oss-120b"
FALLBACK_CEREBRAS_MODEL = "qwen-3.8-27b"
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
DEFAULT_GEMINI_MODEL = "gemini-3.8-flash"
FALLBACK_GEMINI_MODEL = "gemini-3.5-flash-lite"
RESULT_CHARS = 2500
HISTORY_TURNS = 4
OPENAI_TOOLS = [
    {
        "type": "function",
        "function": {"name": t["name"], "description": t["description"], "parameters": t["input_schema"]},
    }
    for t in TOOLS
]


class RateLimited(AIError):
    """Busy or rate limited: worth trying the backup model."""


class SlowModel(RateLimited):
    """Timed out: the faster backup model may still answer."""


class OpenAICompatProvider:
    """Any chat API that speaks the OpenAI chat-completions format with tools."""

    label = "AI"
    service = "AI"
    url = ""
    retry_pause = 1.5
    time_budget = 90.0  # seconds for one question, across all steps
    extra_body: dict = {}
    max_tokens = 700

    def __init__(
        self,
        key: str,
        model: str,
        fallback: str | None = None,
        transport: httpx.BaseTransport | None = None,
        timeout: float = 40.0,
    ):
        if not key:
            raise AIError(f"No {self.service} key")
        self.model, self.fallback = model, fallback if fallback != model else None
        self._http = httpx.Client(
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            timeout=timeout,
            transport=transport,
        )

    # ------------------------------------------------------------ one API call
    def _post(self, model: str, messages: list[dict]) -> dict:
        body = {
            "model": model,
            "messages": messages,
            "tools": OPENAI_TOOLS,
            "tool_choice": "auto",
            "temperature": 0.2,
            "max_tokens": self.max_tokens,
            **self.extra_body,
        }
        try:
            r = self._http.post(self.url, json=body)
        except httpx.TimeoutException:
            raise SlowModel("The free AI took too long to answer. Try again, or ask a shorter question.") from None
        except httpx.HTTPError:
            raise AIError("Couldn't reach the free AI service. Check the connection and try again.") from None
        if r.status_code == 200:
            try:
                return r.json()["choices"][0]
            except (ValueError, KeyError, IndexError, TypeError):
                raise AIError("The free AI sent back something unexpected. Try again.") from None
        detail = ""
        with contextlib.suppress(ValueError, AttributeError, TypeError, KeyError, IndexError):
            data = r.json()
            data = data[0] if isinstance(data, list) else data
            err = data.get("error", {})
            detail = f"{err.get('code', '')} {err.get('status', '')} {err.get('message', '')}".lower()
        bad_key = "api key" in detail or "api_key" in detail
        if r.status_code in (401, 403) or (r.status_code == 400 and bad_key):
            raise AIError(
                f"The {self.service} key isn't valid. The app owner needs to update it in the app's secrets."
            )
        if r.status_code == 429:
            raise RateLimited("The free AI is at its limit for the moment. Wait a minute and try again.")
        if r.status_code in (500, 502, 503, 504):
            raise RateLimited("The free AI service is busy right now. Wait a minute and try again.")
        if r.status_code == 413:
            raise AIError("That was too much for the free AI in one go. Try a narrower question.")
        if r.status_code == 400:
            if "tool" in detail or "function" in detail:
                raise AIError("The free AI got confused using its tools. Try asking another way.")
            raise AIError("The free AI couldn't handle that request. Try asking another way.")
        raise AIError(f"The free AI service had a problem (error {r.status_code}). Try again shortly.")

    def _call(self, messages: list[dict]) -> dict:
        """Main model first. If it's busy or rate limited, wait a moment and use the backup model."""
        try:
            return self._post(self.model, messages)
        except RateLimited:
            if not self.fallback:
                raise
            time.sleep(self.retry_pause)
            return self._post(self.fallback, messages)

    # ------------------------------------------------------------ the tool loop
    def ask(self, problem: Problem, schedule: dict, history: list[dict], question: str) -> dict:
        question = (question or "").strip()[:MAX_QUESTION_CHARS]
        if not question:
            return {"reply": "Ask me something about the schedule.", "staged": None, "tools_used": []}
        tools = ScheduleTools(problem, schedule, max_chars=RESULT_CHARS)
        messages = (
            [{"role": "system", "content": system_prompt(problem)}]
            + clean_history(history, HISTORY_TURNS)
            + [{"role": "user", "content": question}]
        )
        used, reply, text = [], "", ""
        started = time.monotonic()
        for _ in range(MAX_STEPS):
            if time.monotonic() - started > self.time_budget:
                reply = (
                    text + "\n\n" if text else ""
                ) + "That took a while, so I stopped. Try a narrower question."
                break
            choice = self._call(messages)
            msg = choice.get("message") or {}
            text = (msg.get("content") or "").strip()
            calls = msg.get("tool_calls") or []
            if not calls:
                reply = text
                break
            messages.append({"role": "assistant", "content": msg.get("content") or "", "tool_calls": calls})
            for call in calls[:4]:
                fn = call.get("function") or {}
                name = fn.get("name", "")
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                    if not isinstance(args, dict):
                        raise ValueError
                    out, _err = tools.run(name, args)
                except (ValueError, TypeError):
                    out = "Your tool inputs weren't valid JSON. Send them again as a JSON object."
                used.append(name)
                messages.append({"role": "tool", "tool_call_id": call.get("id", ""), "content": out})
            for call in calls[4:]:
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.get("id", ""),
                        "content": "Skipped: max 4 tools per step.",
                    }
                )
        else:
            reply = (
                text + "\n\n" if text else ""
            ) + "I stopped there to keep things quick. Ask me a narrower question."
        if not reply:
            reply = "I couldn't put an answer together. Try asking another way."
        return {"reply": reply, "staged": tools.staged, "tools_used": used}


class GroqProvider(OpenAICompatProvider):
    label = "Groq (free)"
    service = "Groq"
    url = GROQ_URL

    def __init__(
        self, key: str, model: str = DEFAULT_GROQ_MODEL, fallback: str | None = FALLBACK_GROQ_MODEL, **kw
    ):
        super().__init__(key, model, fallback, **kw)


class GeminiProvider(OpenAICompatProvider):
    label = "Google Gemini (free)"
    service = "Gemini"
    url = GEMINI_URL
    # Gemini 3 models think before answering. Low thinking keeps answers fast, and thinking
    # tokens count toward max_tokens, so leave more room than the other services need.
    extra_body = {"reasoning_effort": "low"}
    max_tokens = 2048

    def __init__(
        self, key: str, model: str = DEFAULT_GEMINI_MODEL, fallback: str | None = FALLBACK_GEMINI_MODEL, **kw
    ):
        super().__init__(key, model, fallback, **kw)


class CerebrasProvider(OpenAICompatProvider):
    label = "Cerebras (free)"
    service = "Cerebras"
    url = CEREBRAS_URL
    # The free tier allows about 5 requests a minute per model, so pause a little longer before
    # trying the backup model. gpt-oss thinks before answering, and that counts toward max_tokens.
    retry_pause = 2.0
    max_tokens = 2048

    def __init__(
        self, key: str, model: str = DEFAULT_CEREBRAS_MODEL, fallback: str | None = FALLBACK_CEREBRAS_MODEL, **kw
    ):
        super().__init__(key, model, fallback, **kw)
