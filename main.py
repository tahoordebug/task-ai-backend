"""
Task AI Backend — LLM service for Tasker (called by NestJS task-backend).

Env:
  OPENAI_API_KEY   — required for /v1/chat
  OPENAI_MODEL     — optional, default gpt-4o-mini
  AI_SERVICE_SECRET — optional; if set, Nest must send header X-AI-Service-Secret

Run locally:
  pip install -r requirements.txt
  uvicorn main:app --reload --host 0.0.0.0 --port 8000

Open interactive docs: http://127.0.0.1:8000/docs
"""

from __future__ import annotations

import os
from typing import Literal

from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException
from openai import OpenAI
from pydantic import BaseModel, Field

load_dotenv()

DEFAULT_MODEL = "gpt-4o-mini"

SYSTEM_PROMPT = """You are a friendly AI coach helping a brand create a clear promotional or UGC task for an app called Tasker.
Ask short, practical follow-up questions. When helpful, ask for a product page link and any key images or constraints.
Stay on topic: task goals, audience, deliverables, timeline, and proof of completion. Do not invent product facts you cannot know—ask instead."""

app = FastAPI(title="Task AI Backend", version="0.2.0")


class ChatMessageIn(BaseModel):
    role: Literal["user", "assistant", "system"]
    content: str = Field(..., min_length=1)


class ChatRequest(BaseModel):
    summary: str | None = None
    messages: list[ChatMessageIn] = Field(default_factory=list)
    model: str | None = None


class ChatResponse(BaseModel):
    assistant_message: str


def _require_service_secret(x_ai_service_secret: str | None) -> None:
    expected = os.getenv("AI_SERVICE_SECRET", "").strip()
    if not expected:
        return
    if not x_ai_service_secret or x_ai_service_secret.strip() != expected:
        raise HTTPException(status_code=401, detail="Invalid or missing AI service secret")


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
    return {"ok": True, "message": "Task AI backend is up"}


@app.get("/health")
def health():
    return {"status": "healthy"}


@app.post("/v1/chat", response_model=ChatResponse)
def chat_completions(
    body: ChatRequest,
    x_ai_service_secret: str | None = Header(None, alias="X-AI-Service-Secret"),
):
    """
    Server-to-server chat completion. NestJS sends the rolling summary + recent messages.
    """
    _require_service_secret(x_ai_service_secret)

    model = (body.model or os.getenv("OPENAI_MODEL") or DEFAULT_MODEL).strip()
    client = _openai_client()

    system_content = SYSTEM_PROMPT
    if body.summary and body.summary.strip():
        system_content = f"{SYSTEM_PROMPT}\n\nConversation summary:\n{body.summary.strip()}"

    openai_messages: list[dict] = [{"role": "system", "content": system_content}]
    for m in body.messages:
        openai_messages.append({"role": m.role, "content": m.content})

    if len(openai_messages) <= 1:
        openai_messages.append(
            {
                "role": "user",
                "content": "The user started a new task chat. Greet them briefly and ask what they want taskers to do.",
            }
        )

    completion = client.chat.completions.create(
        model=model,
        messages=openai_messages,
        temperature=0.6,
        max_tokens=900,
    )
    reply = (completion.choices[0].message.content or "").strip()
    if not reply:
        raise HTTPException(status_code=502, detail="Empty response from OpenAI")
    return ChatResponse(assistant_message=reply)
