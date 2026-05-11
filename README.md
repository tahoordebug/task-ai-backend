# task-ai-backend

FastAPI service that powers the AI features for the Task platform:

- `POST /v1/chat` — OpenAI-backed chat / task-generation proxy
- `POST /v1/capture-page` — headless-Chrome (Selenium) page capture, uploaded to S3
- `GET  /health` — liveness probe
- `GET  /api/test` — sanity check

The Nest backend (`task-backend`) is the only intended caller; cross-service
calls are gated by the optional `X-AI-Service-Secret` header.

## Quick start

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # fill in OPENAI_API_KEY
uvicorn main:app --reload --port 8000
```

## Docker

```bash
docker build -t task-ai-backend .
docker run --rm -p 8000:8000 --env-file .env task-ai-backend
```

The image exposes port `8000` and ships a HEALTHCHECK that hits `/health`.

## Environment

See `.env.example` for the full list. The most important ones:

| Variable             | Required | Notes                                                   |
| -------------------- | -------- | ------------------------------------------------------- |
| `OPENAI_API_KEY`     | yes      | Used by `/v1/chat`.                                     |
| `OPENAI_MODEL`       | no       | Defaults to `gpt-4o-mini`.                              |
| `AI_SERVICE_SECRET`  | no       | If set, callers must send `X-AI-Service-Secret` header. |

S3 / Selenium tuning knobs live in `selenium_capture.py` — see that module's
docstring for the exhaustive list.
