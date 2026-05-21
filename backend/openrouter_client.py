import json
import logging
import time

import requests

logger = logging.getLogger(__name__)


class AIClientError(Exception):
    """Raised when the OpenRouter API call fails."""
    pass


def call_openrouter_chat(
    api_key,
    model,
    prompt,
    system_prompt=None,
    temperature=0,
    top_p=1,
    max_tokens=None,
    max_prompt_chars=60_000,
    timeout=120,
    retries=1,
):
    """Call OpenRouter Chat Completions and return the assistant text.

    Args:
        api_key: OpenRouter API key.
        model: Model identifier string.
        prompt: User message content.
        system_prompt: Optional system message.
        temperature: Sampling temperature (0 = deterministic).
        top_p: Nucleus sampling parameter.
        max_tokens: Maximum tokens in the response.
        max_prompt_chars: Hard cap on prompt length to avoid exceeding context
            windows on large QVF files.  Content is truncated with a notice
            rather than silently sending an oversized payload.
        timeout: Request timeout in seconds (default 120).
        retries: Number of retries on transient server errors (5xx / timeout).

    Returns:
        The assistant's reply as a string.

    Raises:
        AIClientError: On missing API key, HTTP errors, or unexpected response
            shapes.  Callers should catch this and fall back gracefully.
    """
    if not api_key:
        raise AIClientError("OPENROUTER_API_KEY is not configured.")

    # Guard against context-window overflows for large QVF files
    if max_prompt_chars and len(prompt) > max_prompt_chars:
        truncation_notice = (
            f"\n\n[NOTE: prompt was truncated from {len(prompt):,} to "
            f"{max_prompt_chars:,} characters to fit the model context window.]"
        )
        prompt = prompt[:max_prompt_chars] + truncation_notice

    url = "https://openrouter.ai/api/v1/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "HTTP-Referer": "https://github.com/genmab/qvf-decoder",
        "X-Title": "QVF Decoder Migration Tool",
    }

    messages = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append({"role": "user", "content": prompt})

    payload = {"model": model, "messages": messages}
    if temperature is not None:
        payload["temperature"] = temperature
    if top_p is not None:
        payload["top_p"] = top_p
    if max_tokens is not None:
        payload["max_tokens"] = max_tokens

    last_exc = None
    for attempt in range(retries + 1):
        try:
            # Use json= so requests sets Content-Type and serialises correctly;
            # passing data=json.dumps() bypasses requests' built-in handling.
            response = requests.post(url, headers=headers, json=payload, timeout=timeout)
        except requests.exceptions.Timeout as exc:
            last_exc = exc
            logger.warning(
                "OpenRouter API timed out on attempt %d/%d.", attempt + 1, retries + 1
            )
            if attempt < retries:
                time.sleep(2 ** attempt)
            continue
        except requests.exceptions.ConnectionError as exc:
            raise AIClientError(f"Could not connect to OpenRouter API: {exc}") from exc

        # Retry on server-side errors
        if response.status_code >= 500 and attempt < retries:
            logger.warning(
                "OpenRouter API returned %s on attempt %d/%d; retrying…",
                response.status_code, attempt + 1, retries + 1,
            )
            time.sleep(2 ** attempt)
            continue

        if not response.ok:
            try:
                detail = response.json()
            except Exception:
                detail = response.text
            raise AIClientError(
                f"OpenRouter API returned HTTP {response.status_code}: {detail}"
            )

        try:
            result = response.json()
            return result["choices"][0]["message"]["content"]
        except (KeyError, IndexError, ValueError) as exc:
            raise AIClientError(
                f"Unexpected OpenRouter response shape: {exc}. "
                f"Raw response: {response.text[:500]}"
            ) from exc

    raise AIClientError(
        f"OpenRouter API request failed after {retries + 1} attempt(s): {last_exc}"
    )
