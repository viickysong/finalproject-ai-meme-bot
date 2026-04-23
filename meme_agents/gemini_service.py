"""Gemini client helpers: chat, JSON plans, image generation, trends, stylize."""

from __future__ import annotations

import json
import logging
import re
import time
from json import JSONDecoder
from typing import Any, cast

from google import genai
from google.genai import errors
from google.genai import types

from app import settings

logger = logging.getLogger(__name__)

# One shared client for the process. Creating a new genai.Client() per request can
# trigger RuntimeError: "Cannot send a request, as the client has been closed."
_genai_client: genai.Client | None = None
_RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}
_RETRY_BACKOFF_SECONDS = [1.0, 2.0, 4.0, 8.0]


def _client() -> genai.Client:
    global _genai_client
    if not settings.GEMINI_API_KEY:
        raise RuntimeError("Set GEMINI_API_KEY (or GOOGLE_API_KEY) to use AI Studio.")
    if _genai_client is None:
        _genai_client = genai.Client(api_key=settings.GEMINI_API_KEY)
    return _genai_client


def _dedupe_models(models: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for model in models:
        if model and model not in seen:
            seen.add(model)
            out.append(model)
    return out


def _status_code(exc: errors.APIError) -> int | None:
    return cast(int | None, getattr(exc, "code", None) or getattr(exc, "status_code", None))


def _generate_content_with_retries(
    *, models: list[str], contents: Any, config: types.GenerateContentConfig
) -> types.GenerateContentResponse:
    all_models = _dedupe_models(models)
    if not all_models:
        raise RuntimeError("No Gemini models configured")

    last_exc: errors.APIError | None = None
    for model in all_models:
        for attempt, delay in enumerate([0.0, *_RETRY_BACKOFF_SECONDS], start=1):
            if delay > 0:
                time.sleep(delay)
            try:
                return _client().models.generate_content(
                    model=model,
                    contents=contents,
                    config=config,
                )
            except errors.APIError as exc:
                status_code = _status_code(exc)
                if status_code not in _RETRYABLE_STATUS_CODES:
                    raise
                last_exc = exc
                logger.warning(
                    "Gemini transient error (model=%s status=%s attempt=%s/%s).",
                    model,
                    status_code,
                    attempt,
                    len(_RETRY_BACKOFF_SECONDS) + 1,
                )
        logger.warning("Gemini model %s exhausted retries, trying next fallback.", model)

    if last_exc is not None:
        raise last_exc
    raise RuntimeError("Unexpected retry loop exit while calling Gemini")


def generate_text(
    system: str,
    user: str,
    *,
    temperature: float = 0.7,
    tools: list[types.Tool] | None = None,
) -> str:
    if tools:
        cfg = types.GenerateContentConfig(
            system_instruction=system,
            temperature=temperature,
            tools=cast(Any, tools),
        )
    else:
        cfg = types.GenerateContentConfig(
            system_instruction=system,
            temperature=temperature,
        )
    resp = _generate_content_with_retries(
        models=[settings.GEMINI_TEXT_MODEL, *settings.GEMINI_TEXT_FALLBACK_MODELS],
        contents=user,
        config=cfg,
    )
    return _text_from_response(resp)


def chat_turn(
    system: str,
    history: list[dict[str, str]],
    user_message: str,
    *,
    temperature: float = 0.7,
) -> str:
    """Single turn with prior messages as plain role/content pairs."""
    parts: list[types.Content] = []
    for m in history:
        role = "user" if m["role"] == "user" else "model"
        parts.append(types.Content(role=role, parts=[types.Part(text=m["content"])]))
    parts.append(types.Content(role="user", parts=[types.Part(text=user_message)]))
    cfg = types.GenerateContentConfig(
        system_instruction=system,
        temperature=temperature,
    )
    resp = _generate_content_with_retries(
        models=[settings.GEMINI_TEXT_MODEL, *settings.GEMINI_TEXT_FALLBACK_MODELS],
        contents=cast(Any, parts),
        config=cfg,
    )
    return _text_from_response(resp)


def generate_json_text(system: str, user: str) -> str:
    cfg = types.GenerateContentConfig(
        system_instruction=system,
        temperature=0.4,
        response_mime_type="application/json",
    )
    resp = _generate_content_with_retries(
        models=[settings.GEMINI_TEXT_MODEL, *settings.GEMINI_TEXT_FALLBACK_MODELS],
        contents=user,
        config=cfg,
    )
    return _text_from_response(resp)


def _strip_json_markdown_fence(text: str) -> str:
    """Remove ``` / ```json fences the model sometimes adds despite JSON mode."""
    t = text.strip()
    if not t.startswith("```"):
        return t
    lines = t.splitlines()
    if lines and lines[0].strip().startswith("```"):
        lines = lines[1:]
    while lines and lines[-1].strip() == "":
        lines.pop()
    if lines and lines[-1].strip().startswith("```"):
        lines = lines[:-1]
    return "\n".join(lines).strip()


def _trim_to_json_start(text: str) -> str:
    for i, c in enumerate(text):
        if c in "{[":
            return text[i:]
    return text


def _drop_illegal_trailing_commas(text: str) -> str:
    """Fix occasional trailing commas before } or ] (invalid in strict JSON)."""
    out = text
    prev = None
    while prev != out:
        prev = out
        out = re.sub(r",(\s*[}\]])", r"\1", out)
    return out


def _parse_model_json(raw: str) -> Any:
    """
    Parse JSON from Gemini output. Models may wrap JSON in fences, add prose,
    or emit trailing commas — strict json.loads then fails with
    'Expecting property name enclosed in double quotes'.
    """
    s = _strip_json_markdown_fence(raw)
    s = _trim_to_json_start(s)
    decoder = JSONDecoder()
    try:
        return decoder.raw_decode(s)[0]
    except json.JSONDecodeError as first_err:
        s2 = _drop_illegal_trailing_commas(s)
        try:
            return decoder.raw_decode(s2)[0]
        except json.JSONDecodeError:
            logger.warning("Model JSON parse failed (first error at pos %s): %s", first_err.pos, first_err.msg)
            raise


def generate_json_object(system: str, user: str) -> Any:
    raw = generate_json_text(system, user)
    return _parse_model_json(raw)


def extract_trends_web(
    platform: str,
    audience: str,
    meme_type: str,
    search_terms: list[str],
) -> dict[str, Any]:
    """Uses Gemini Google Search tool when available; falls back to model-only JSON."""
    prompt = f"""You are researching CURRENT meme and short-form social trends only.

Scope (STRICT):
- Trending meme topics, templates, and reaction formats on this platform
- Viral caption styles, punchline rhythms, one-liner / two-line joke structures
- Popular reaction GIF / image macros and how people phrase them
- Recurring visual tropes (text placement, stickers, greenscreen jokes) — not stock photography trends
- Platform-specific meme tone (e.g. TikTok vs Instagram vs group chat)

Do NOT summarize unrelated world news, politics, sports scores, or finance unless they are directly driving meme formats on this platform.

Platform: {platform}
Audience / social context: {audience}
Meme / content type: {meme_type}
Search terms to lean on: {search_terms}

Use web search. After searching, distill findings into what a meme creator would actually use."""

    tools = [types.Tool(google_search=types.GoogleSearch())]
    try:
        notes = generate_text(
            "You are a trend researcher. Be concise and meme-specific.",
            prompt,
            tools=tools,
            temperature=0.35,
        )
        data = generate_json_object(
            "Convert research notes into JSON only. No markdown. "
            "Keep every trend meme- or short-form-social-specific; drop unrelated news.",
            notes + """

Schema:
{
  "trend_extraction_requested": true,
  "skipped": false,
  "platforms_searched": ["string"],
  "search_terms_used": ["string"],
  "extracted_trends": [{"title": "", "detail": ""}],
  "caption_styles": ["string"],
  "joke_formats": ["string"],
  "visual_tropes": ["string"],
  "relevance_explanation": "string"
}""",
        )
        if isinstance(data, dict):
            data.setdefault("trend_extraction_requested", True)
            data.setdefault("skipped", False)
        return data
    except Exception as e:
        logger.warning(
            "Trend web extraction failed (%s); using model-only fallback.", e
        )
        return generate_json_object(
            "You output only valid JSON.",
            f"""Infer plausible current trends for:
Platform: {platform}
Audience: {audience}
Meme type: {meme_type}
Search terms: {search_terms}

{{
  "trend_extraction_requested": true,
  "skipped": false,
  "platforms_searched": [],
  "search_terms_used": {json.dumps(search_terms)},
  "extracted_trends": [],
  "caption_styles": [],
  "joke_formats": [],
  "visual_tropes": [],
  "relevance_explanation": "Fallback without live web search ({e!s})."
}}""",
        )


def skip_trends() -> dict[str, Any]:
    return {
        "trend_extraction_requested": False,
        "skipped": True,
        "platforms_searched": [],
        "search_terms_used": [],
        "extracted_trends": [],
        "caption_styles": [],
        "joke_formats": [],
        "visual_tropes": [],
        "relevance_explanation": "User opted out of trend extraction.",
    }


def generate_image_bytes(prompt: str) -> bytes:
    """Cartoon / illustration — Gemini image-capable model."""
    cfg = types.GenerateContentConfig(
        response_modalities=["IMAGE", "TEXT"],
        temperature=0.9,
    )
    resp = _generate_content_with_retries(
        models=[settings.GEMINI_IMAGE_MODEL, *settings.GEMINI_IMAGE_FALLBACK_MODELS],
        contents=prompt,
        config=cfg,
    )
    return _first_image_bytes(resp)


def stylize_anchor_bytes(image_bytes: bytes, mime: str, instruction: str) -> bytes:
    """Image-conditioned edit / stylization."""
    p = types.Part.from_bytes(data=image_bytes, mime_type=mime)
    cfg = types.GenerateContentConfig(
        response_modalities=["IMAGE", "TEXT"],
        temperature=0.6,
    )
    resp = _generate_content_with_retries(
        models=[settings.GEMINI_IMAGE_MODEL, *settings.GEMINI_IMAGE_FALLBACK_MODELS],
        contents=cast(
            Any,
            [
                types.Content(
                    role="user",
                    parts=[
                        p,
                        types.Part(
                            text=instruction
                            + " Keep the subject recognizable; cartoon or filter-like stylization."
                        ),
                    ],
                )
            ],
        ),
        config=cfg,
    )
    return _first_image_bytes(resp)


def _text_from_response(resp: types.GenerateContentResponse) -> str:
    if not resp.candidates:
        return ""
    content = resp.candidates[0].content
    if not content or not content.parts:
        return ""
    parts = content.parts
    out: list[str] = []
    for part in parts:
        if part.text:
            out.append(part.text)
    return "\n".join(out).strip()


def _first_image_bytes(resp: types.GenerateContentResponse) -> bytes:
    if not resp.candidates:
        raise RuntimeError("No image candidates returned")
    content = resp.candidates[0].content
    if not content or not content.parts:
        raise RuntimeError("No content parts")
    for part in content.parts:
        if part.inline_data and part.inline_data.data:
            return part.inline_data.data
    raise RuntimeError("Model returned no inline image data")
