"""
Task AI Backend — LLM service for Tasker (called by NestJS task-backend).

Env:
  OPENAI_API_KEY   — required for /v1/chat
  OPENAI_MODEL     — optional, default gpt-4o-mini
  AI_SERVICE_SECRET — optional; if set, Nest must send header X-AI-Service-Secret
  LOG_LEVEL        — optional, default INFO (DEBUG for more verbose HTTP /health)
  SELENIUM_HEADLESS — set 1/true to hide Chrome (default: **visible** window)
  SELENIUM_NO_SANDBOX — 1/true forces Chrome --no-sandbox (try on macOS if capture fails; default on Linux for Docker/ECS)
  CAPTURE_LOCAL_DIR — subfolder under this repo for saved PNGs (default captures)
  SELENIUM_SCROLL_BOTTOM_PAUSE_MS — pause at page bottom between scroll passes (default 800)
  SELENIUM_POST_NAV_DELAY_MS, SELENIUM_PAGE_LOAD_TIMEOUT_SEC — tuning (see selenium_capture.py)
  AWS_* — optional S3; if AWS_S3_BUCKET is set, Nest receives a URL to load the image (presigned GET by default for private buckets).
  S3_PRESIGNED_EXPIRES_SECONDS, S3_USE_CANONICAL_OBJECT_URL — see selenium_capture.py module docstring

Run locally:
  pip install -r requirements.txt
  Google Chrome must be installed (Selenium uses Chrome + ChromeDriver from webdriver-manager).
  uvicorn main:app --reload --host 0.0.0.0 --port 8000

Open interactive docs: http://127.0.0.1:8000/docs
"""

from __future__ import annotations

import base64
import logging
import os
import time
from typing import Any, Literal, Union

from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, Request
from openai import OpenAI
from pydantic import BaseModel, Field, model_validator
from starlette.middleware.base import BaseHTTPMiddleware

from selenium_capture import capture_url_to_png, is_safe_capture_url

load_dotenv()

DEFAULT_MODEL = "gpt-4o-mini"

_LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()


def _setup_logging() -> None:
    level = getattr(logging, _LOG_LEVEL, logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


_setup_logging()
log = logging.getLogger("task_ai")

SYSTEM_PROMPT = """You are a friendly AI coach helping a brand create a clear promotional or UGC task for an app called Tasker.
The user message may include **[Extracted page / product data]** from their live link (prices, ratings, review counts, sales signals, bullets, review snippets). Treat that block as the source of truth for those facts—quote or summarize it explicitly in your reply (short bullet list is fine), then ask focused follow-ups.
When images are attached, use them only to complement the extract (layout, photos); do not invent numbers that are not in the extract or clearly visible in images.
Stay on topic: task goals, audience, deliverables, timeline, and proof of completion. Be concise but complete: show the key extracted facts before your questions.

When you ask clarifying questions that can be answered with fixed choices, end your reply with a single fenced JSON block (after your normal markdown) so the app can show pickers. The opening fence must be exactly three backticks then tasker_followups on the same line (do not use a json-labeled markdown code fence such as three backticks plus json—use tasker_followups only).
The JSON must be valid and match this shape: {"version":1,"questions":[{"id":"stable_snake_case","prompt":"Short question text","selectionMode":"single"|"multiple","options":[{"id":"opt_id","label":"Label shown in UI"}...],"allowOther":true|false}]}
Rules: (1) Put your user-visible explanation and numbered questions in markdown above the fence; the fence is stripped before display. (2) Each question id must be unique; option ids unique within a question. (3) For single-choice, use selectionMode single; for multiple objectives use multiple. (4) If allowOther is true, include an option with id "other" and label "Other". (5) At most 8 questions and 16 options per question. (6) Omit the fence entirely if you are only giving narrative advice with no structured choices."""

app = FastAPI(title="Task AI Backend", version="0.2.0")


class RequestLoggingMiddleware(BaseHTTPMiddleware):
    """Log every HTTP request and response status (English)."""

    async def dispatch(self, request: Request, call_next):
        start = time.perf_counter()
        client = request.client.host if request.client else "unknown"
        log.info(
            "[HTTP] Incoming request: %s %s (client=%s)",
            request.method,
            request.url.path,
            client,
        )
        try:
            response = await call_next(request)
        except Exception:
            elapsed_ms = (time.perf_counter() - start) * 1000
            log.exception(
                "[HTTP] Request failed after %.0f ms: %s %s",
                elapsed_ms,
                request.method,
                request.url.path,
            )
            raise
        elapsed_ms = (time.perf_counter() - start) * 1000
        log.info(
            "[HTTP] Completed: %s %s -> HTTP %s in %.0f ms",
            request.method,
            request.url.path,
            response.status_code,
            elapsed_ms,
        )
        return response


app.add_middleware(RequestLoggingMiddleware)


class ChatMessageIn(BaseModel):
    role: Literal["user", "assistant", "system"]
    content: Union[str, list[dict[str, Any]]]

    @model_validator(mode="after")
    def _content_nonempty(self) -> ChatMessageIn:
        c = self.content
        if isinstance(c, str):
            if not c.strip():
                raise ValueError("content must not be empty")
        elif isinstance(c, list):
            if len(c) == 0:
                raise ValueError("content list must not be empty")
        else:
            raise ValueError("content must be a string or a list of parts")
        return self


class ChatRequest(BaseModel):
    summary: str | None = None
    messages: list[ChatMessageIn] = Field(default_factory=list)
    model: str | None = None
    has_vision: bool | None = None


class ChatResponse(BaseModel):
    assistant_message: str


class CapturePageRequest(BaseModel):
    url: str = Field(..., min_length=8, max_length=2048)


class CapturePageResponse(BaseModel):
    """Nest prefers `public_url` when present (S3 upload done in Python). Else uses `image_base64`."""

    public_url: str | None = None
    image_base64: str | None = None
    local_path: str | None = Field(
        None,
        description="Path under task-ai-backend repo where the PNG was saved (e.g. captures/2026…_host_abc.png)",
    )
    page_extract: dict | None = Field(
        None,
        description="Structured text scraped from the DOM (e.g. title, prices, rating, reviews, bullets) for the LLM.",
    )


def _require_service_secret(x_ai_service_secret: str | None) -> None:
    expected = os.getenv("AI_SERVICE_SECRET", "").strip()
    if not expected:
        log.info("[Auth] AI_SERVICE_SECRET is not set — skipping service-secret check.")
        return
    if not x_ai_service_secret or x_ai_service_secret.strip() != expected:
        log.warning("[Auth] Rejected request: invalid or missing X-AI-Service-Secret.")
        raise HTTPException(status_code=401, detail="Invalid or missing AI service secret")
    log.info("[Auth] Service secret validated.")


def _openai_client() -> OpenAI:
    key = os.getenv("OPENAI_API_KEY", "").strip()
    if not key:
        raise HTTPException(
            status_code=503,
            detail="OPENAI_API_KEY is not configured on the AI service",
        )
    return OpenAI(api_key=key)


@app.get("/api/test")
def test_api():
    log.info("[API] /api/test — health probe (JSON ok).")
    return {"ok": True, "message": "Task AI backend is up"}


@app.get("/health")
def health():
    log.debug("[API] /health — liveness check.")
    return {"status": "healthy"}


@app.post("/v1/chat", response_model=ChatResponse)
def chat_completions(
    body: ChatRequest,
    x_ai_service_secret: str | None = Header(None, alias="X-AI-Service-Secret"),
):
    """
    Server-to-server chat completion. NestJS sends the rolling summary + recent messages.
    """
    log.info("[AI/chat] POST /v1/chat — chat completion request received.")
    _require_service_secret(x_ai_service_secret)

    model = (body.model or os.getenv("OPENAI_MODEL") or DEFAULT_MODEL).strip()
    summary_len = len(body.summary.strip()) if body.summary and body.summary.strip() else 0
    log.info(
        "[AI/chat] Request details: model=%s, incoming_messages=%d, summary_chars=%d",
        model,
        len(body.messages),
        summary_len,
    )
    for i, m in enumerate(body.messages):
        if isinstance(m.content, str):
            preview = (m.content[:120] + "…") if len(m.content) > 120 else m.content
            log.info(
                "[AI/chat]   message[%d] role=%s chars=%d preview=%r",
                i,
                m.role,
                len(m.content),
                preview,
            )
        else:
            log.info(
                "[AI/chat]   message[%d] role=%s multimodal_parts=%d",
                i,
                m.role,
                len(m.content),
            )

    client = _openai_client()
    log.info("[AI/chat] OpenAI client ready. Building prompt messages.")

    system_content = SYSTEM_PROMPT
    if body.summary and body.summary.strip():
        system_content = f"{SYSTEM_PROMPT}\n\nConversation summary:\n{body.summary.strip()}"

    openai_messages: list[dict] = [{"role": "system", "content": system_content}]
    for m in body.messages:
        openai_messages.append({"role": m.role, "content": m.content})

    has_vision = body.has_vision
    if has_vision is None:
        has_vision = any(isinstance(m.content, list) for m in body.messages)

    if len(openai_messages) <= 1:
        log.info(
            "[AI/chat] No user/assistant content after system — injecting bootstrap user message."
        )
        openai_messages.append(
            {
                "role": "user",
                "content": "The user started a new task chat. Greet them briefly and ask what they want taskers to do.",
            }
        )

    max_tokens = 1500 if has_vision else 950
    log.info(
        "[AI/chat] Calling OpenAI chat.completions.create (temperature=0.55, max_tokens=%d)…",
        max_tokens,
    )
    t0 = time.perf_counter()
    completion = client.chat.completions.create(
        model=model,
        messages=openai_messages,
        temperature=0.55,
        max_tokens=max_tokens,
    )
    elapsed = time.perf_counter() - t0
    choice0 = completion.choices[0] if completion.choices else None
    finish = getattr(choice0, "finish_reason", None) if choice0 else None
    usage = getattr(completion, "usage", None)
    if usage is not None:
        log.info(
            "[AI/chat] OpenAI response received in %.2fs — completion_id=%s finish_reason=%s prompt_tokens=%s completion_tokens=%s total=%s",
            elapsed,
            getattr(completion, "id", None),
            finish,
            getattr(usage, "prompt_tokens", None),
            getattr(usage, "completion_tokens", None),
            getattr(usage, "total_tokens", None),
        )
    else:
        log.info(
            "[AI/chat] OpenAI response received in %.2fs — completion_id=%s finish_reason=%s (no usage in response)",
            elapsed,
            getattr(completion, "id", None),
            finish,
        )

    reply = (choice0.message.content or "").strip() if choice0 and choice0.message else ""
    if not reply:
        log.error("[AI/chat] OpenAI returned empty assistant content.")
        raise HTTPException(status_code=502, detail="Empty response from OpenAI")
    reply_preview = (reply[:200] + "…") if len(reply) > 200 else reply
    log.info(
        "[AI/chat] Assistant message ready: length=%d chars, preview=%r",
        len(reply),
        reply_preview,
    )
    return ChatResponse(assistant_message=reply)


@app.post("/v1/capture-page", response_model=CapturePageResponse)
def capture_page(
    body: CapturePageRequest,
    x_ai_service_secret: str | None = Header(None, alias="X-AI-Service-Secret"),
):
    """
    Full-page PNG screenshot of a public http(s) URL (Selenium + Chrome).
    Optional S3 upload when AWS_S3_BUCKET is set — then `public_url` is returned.
    Server-to-server only; same secret as /v1/chat when AI_SERVICE_SECRET is set.
    """
    log.info("[Capture] POST /v1/capture-page — screenshot request received.")
    _require_service_secret(x_ai_service_secret)
    url = body.url.strip()
    log.info("[Capture] Validating URL allowlist (SSRF guard)…")
    if not is_safe_capture_url(url):
        log.warning("[Capture] URL rejected by safety rules.")
        raise HTTPException(status_code=400, detail="URL is not allowed for capture")
    log.info("[Capture] URL accepted. Starting Selenium capture (see task_ai.selenium logger).")
    t0 = time.perf_counter()
    try:
        png, s3_public_url, local_rel, page_extract = capture_url_to_png(url)
    except Exception as e:
        elapsed = time.perf_counter() - t0
        msg = str(e).strip() or "capture failed"
        log.exception(
            "[Capture] Selenium capture failed after %.2fs: %s",
            elapsed,
            msg[:500],
        )
        raise HTTPException(status_code=502, detail=msg[:800]) from e
    elapsed = time.perf_counter() - t0
    if not png:
        log.error("[Capture] Screenshot buffer empty after %.2fs.", elapsed)
        raise HTTPException(status_code=502, detail="Empty screenshot")
    if s3_public_url:
        log.info(
            "[Capture] Success in %.2fs — PNG bytes=%d, S3 public_url + local file=%s",
            elapsed,
            len(png),
            local_rel,
        )
        return CapturePageResponse(
            public_url=s3_public_url,
            image_base64=None,
            local_path=local_rel,
            page_extract=page_extract or None,
        )
    image_b64 = base64.b64encode(png).decode("ascii")
    log.info(
        "[Capture] Success in %.2fs — PNG bytes=%d, base64 length=%d, local file=%s (Nest may upload to S3).",
        elapsed,
        len(png),
        len(image_b64),
        local_rel,
    )
    return CapturePageResponse(
        public_url=None,
        image_base64=image_b64,
        local_path=local_rel,
        page_extract=page_extract or None,
    )
