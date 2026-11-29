"""
Silent Mirror — Model Router

Tries Gemini first. If Gemini raises a rate-limit / quota /
token-limit error, automatically retries the same conversation through
Groq instead. Both providers are normalized to return a single plain
string, so the rest of app.py never needs to know which one answered.

Requires GEMINI_API_KEY set alongside GROQ_API_KEY in Railway.
"""

import os
import logging
from groq import Groq
from google import genai
from google.genai import types as genai_types

logger = logging.getLogger(__name__)

groq_client = Groq(api_key=os.environ.get("GROQ_API_KEY"))
gemini_client = genai.Client(api_key=os.environ.get("GEMINI_API_KEY"))

GROQ_MODEL = "openai/gpt-oss-120b"
# gemini-2.0-flash was shut down by Google on June 1, 2026 — every call
# was hitting a 404, which never matched the fallback-worthy checks
# below, so it failed outright on every message with no fallback.
# gemini-3.5-flash is Google's own stated migration target.
GEMINI_MODEL = "gemini-3.5-flash"

# Status codes/messages that mean "this provider is out of capacity right
# now" as opposed to a real bug worth surfacing as an error.
RATE_LIMIT_STATUS_CODES = {429, 503}


def _is_fallback_worthy_error(exc: Exception) -> bool:
    """
    True for failures that mean 'this provider can't answer right now'
    — rate limits, quota, capacity/availability issues, AND the known
    gpt-oss empty-completion bug. False for genuine bugs that should
    surface as errors, not get silently masked by switching providers.

    Checks several possible attribute names, not just one — SDK
    exception classes don't reliably expose the HTTP status under the
    same attribute name, so a single getattr(exc, "status_code") can
    silently miss a real 503. Also checks "503"/"429" directly in the
    string form as a final safety net.
    """
    for attr in ("status_code", "code", "http_status"):
        status = getattr(exc, attr, None)
        if status in RATE_LIMIT_STATUS_CODES:
            return True

    msg = str(exc).lower()
    return any(kw in msg for kw in [
        "rate limit", "quota", "token limit", "resource_exhausted",
        "empty completion",  # matches the RuntimeError raised in _call_groq
        "unavailable", "high demand", "overloaded", "503", "429",
        "try again later",
    ])


def _call_gemini(system_prompt: str, messages: list, max_tokens: int) -> str:
    """
    messages: list of {"role": "user"|"assistant", "content": str}
    Gemini expects role "user"/"model", so "assistant" gets remapped.
    """
    contents = []
    for m in messages:
        role = "model" if m["role"] == "assistant" else "user"
        contents.append(
            genai_types.Content(
                role=role,
                parts=[genai_types.Part.from_text(text=m["content"])],
            )
        )

    response = gemini_client.models.generate_content(
        model=GEMINI_MODEL,
        contents=contents,
        config=genai_types.GenerateContentConfig(
            system_instruction=system_prompt,
            max_output_tokens=max_tokens,
            # Gemini 3.5 Flash is a reasoning model — "minimal" is
            # Google's own documented recommendation for high-throughput
            # chat specifically. Without this, default thinking effort
            # is "medium," which reportedly adds real latency (TTFT up
            # to ~17s at "high") and risks the same reasoning-budget-
            # eats-output-tokens failure we just fixed for Groq's
            # gpt-oss model — same category of model, same precaution.
            thinking_config=genai_types.ThinkingConfig(thinking_level="minimal"),
        ),
    )

    text = (response.text or "").strip()
    if not text:
        raise RuntimeError("empty completion from gemini")
    return text


def _call_groq(system_prompt: str, messages: list, max_tokens: int) -> str:
    """
    messages: list of {"role": "user"|"assistant", "content": str}
    Groq's chat completions API is OpenAI-shaped, so we just prepend
    the system message.
    """
    full_messages = [{"role": "system", "content": system_prompt}] + messages

    response = groq_client.chat.completions.create(
        model=GROQ_MODEL,
        messages=full_messages,
        max_tokens=max_tokens,
        # gpt-oss-120b is a reasoning model — it spends tokens on hidden
        # chain-of-thought before the visible answer. "low" keeps that
        # spend small so max_tokens isn't eaten before real content
        # appears. Documented Groq behavior, not a guess — this was
        # dropped in a rewrite and needed restoring.
        reasoning_effort="low",
    )

    text = (response.choices[0].message.content or "").strip()
    if not text:
        # Known gpt-oss bug: reasoning tokens eat the budget before any
        # visible content is produced, even with reasoning_effort=low.
        raise RuntimeError("empty completion from groq (reasoning budget exhausted)")
    return text


def get_completion(
    system_prompt: str,
    messages: list,
    max_tokens: int = 700
) -> tuple[str, str]:
    """
    Returns (reply_text, provider_used).

    Tries Gemini first; falls back to Groq only on
    rate-limit/quota-style failures.
    """
    try:
        return _call_gemini(system_prompt, messages, max_tokens), "gemini"

    except Exception as e:
        if not _is_fallback_worthy_error(e):
            logger.exception("Gemini failed with a non-fallback error")
            raise  # real bug — don't mask it

        logger.warning("Gemini unavailable, falling back to Groq: %s", e)

        try:
            return _call_groq(system_prompt, messages, max_tokens), "groq"

        except Exception as groq_error:
            raise RuntimeError(
                f"Both providers failed. "
                f"Gemini: {e} | Groq: {groq_error}"
            ) from groq_error