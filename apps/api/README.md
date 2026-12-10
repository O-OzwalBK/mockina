# API

The FastAPI application exposes the backend over JSON.

Run it from the repository root after
`uv sync --all-packages`:

```powershell
cd apps/api
uv run fastapi dev src/api/main.py
```

Open `http://127.0.0.1:8000/docs` for the generated OpenAPI reference.
`/health` does not call the model.
Developer model tools are registered only when `API_DEV_ROUTES=true`; keep that setting false in deployed copies.

**Run one process.** The per-session locks, the grading queue, the skill catalog and the other in-memory state belong to a single process. In a deployed copy start the server with one worker:

```powershell
uv run fastapi run src/api/main.py --workers 1
```

## Product routes

Everything the web app uses lives under `/v1`.

The generated reference at `/docs` shows every request and response shape; this table is the map.

| Route | Auth | Success | What it does |
| ----- | ---- | ------- | ------------ |
| `GET /health` | none | 200 | Reports that the server is up. Never calls the model. |
| `GET /v1/capabilities` | none | 200 | Retention, optional features and the input limits. |
| `POST /v1/identity` | none | 201 | Creates an anonymous identity and returns its token once. |
| `DELETE /v1/identity` | token | 204 | Deletes the identity and all its data. |
| `POST /v1/preparations` | token | 201 | Saves a job description (and optional resume). |
| `GET /v1/preparations` | token | 200 | Lists preparations, newest first. |
| `GET /v1/preparations/{id}` | token | 200 | Reads one preparation. |
| `PATCH /v1/preparations/{id}` | token | 200 | Edits a preparation that has no session yet. |
| `DELETE /v1/preparations/{id}` | token | 204 | Deletes it with its sessions and skills. |
| `POST /v1/preparations/{id}/sessions` | token | 201 | Starts an empty session. |
| `GET /v1/preparations/{id}/sessions` | token | 200 | Lists its sessions, newest first. |
| `GET /v1/sessions/{id}` | token | 200 | Reads a session with every turn, answer and grade. |
| `POST /v1/sessions/{id}/turns` | token | 200 or 201 | Asks the next question. |
| `PUT /v1/sessions/{id}/turns/{question_id}/answer` | token | 200 | Stores an answer and queues grading. |
| `GET /v1/sessions/{id}/status` | token | 200 | Polls how far grading has got. |
| `POST /v1/sessions/{id}/turns/{question_id}/regrade` | token | 202 | Retries a grade that failed. |
| `POST /v1/sessions/{id}/complete` | token | 200 | Ends the session as completed. |
| `POST /v1/sessions/{id}/abandon` | token | 200 | Ends the session without finishing it. |

A preparation is the job you practise for, and it can have many sessions. Starting its first session locks its job text: a `PATCH` after that answers 409 `preparation_locked`.
A session needs at least one answered question to be completed.

## Authentication

There are no accounts for now.

`POST /v1/identity` creates an anonymous user and returns a random `token` **once**; the server keeps only its SHA-256 hash, so a copy of the database cannot be used to act as anybody.

Every route marked "token" in the table above expects it:

```
Authorization: Bearer <token>
```

A missing header, another scheme, an empty token and an unknown token all answer the same 401 `unauthorized`, so a caller cannot tell the cases apart.

Somebody else's preparation, session or question answers 404 `not_found`, exactly like one that never existed.

`DELETE /v1/identity` removes the user and everything under them in one step, and the token stops working.

## Developer routes

All routes with a `/dev` prefix is a developer route meant for testing.

`POST /v1/dev/extract-skills` accepts a job title and description and returns a validated skill graph with `elapsed_ms`. It deliberately has no resume field: skill extraction is based on the job. The request uses the same title and description limits as `PreparationCreate` and rejects unknown fields. The endpoint uses the app's configured `LLM` and in-memory catalog; tests can replace both through FastAPI dependency overrides.

`POST /v1/dev/extract-skills/raw?job_title=...` takes the job description as a `text/plain` body, so a description pasted from a job board needs no JSON escaping at all. It applies the same limits and returns the same response as the JSON route.

`POST /v1/dev/grade` grades one answer with the supplied question and job title and returns the evaluation, elapsed time, and provider token counts. It stores nothing.

A route that receives an answer must answer at once, but grading takes seconds. So the route stores the answer, hands a small job (three ids) to a `GradingWorker`, and returns. The worker reads the turn from the store, asks the evaluator to grade it, and writes the result back:

    route --> submit(job) --> queue --> worker --> evaluator --> store (graded or grading_failed)

Rules the worker keeps:

- One job per turn at a time. A turn that is submitted again while it is queued or running is remembered and checked once more afterwards, so a Retry pressed at the wrong moment is never lost, and a repeated request never grades the same turn twice.
- Nothing is lost on shutdown. A job that is stopped records nothing, so its turn stays `awaiting_grade`, and the next start queues every such turn again.
- A turn that has already been graded, or whose data was deleted, is a normal outcome, not an error.
- Nothing private is stored or logged. A failed turn keeps a fixed sentence chosen by the kind of error, and each job logs one line with its outcome and usage numbers.

The queue lives in the memory of one process, so run the API with `--workers 1`.

`POST /v1/dev/complete` sends a supplied conversation to the model, and `GET /v1/dev/model` reports non-secret configuration details.

These are also developer-only routes.

## Interview questions

`POST /v1/sessions/{session_id}/turns` asks the next question of a session. It is safe to repeat: while a question is waiting for its answer, the same question comes back with status 200 and the model is not asked again; otherwise a new question is stored and the answer is 201.

The skills a preparation is asked about are extracted **lazily**. Nothing is extracted when the preparation is created.

The first question of a preparation reads the job description, asks the model for a skill graph, and saves it on the preparation. Every later question, in any session of that preparation, reuses the saved graph. Creating the first session locks the job text, so the graph is always built from the final text, and a preparation that is never practised never costs a model call. If writing the question fails after the extraction, the graph is kept, so the retry does not pay for it again.

Two requests that need the same work do not do it twice: a lock per session stops two questions being asked at once, and a lock per preparation stops two extractions. These locks live in the memory of one process, so run the API as a single process (`--workers 1`).

A question that takes longer than `API_TURN_TIMEOUT_SECONDS` (default 90) answers 504
`llm_timeout`, which is retryable. `409 session_finished` means the interview has no more
questions (`details.reason` says why); `409 invalid_state` means the session is completed or abandoned.

**Interview length.** How the interview ends is decided once, when the server starts, by
`resolve_interview_config`: today it is `ENGINE_DEFAULT_QUESTION_COUNT` questions (5 by default). The value is not stored with the session. If you change `ENGINE_DEFAULT_QUESTION_COUNT` and restart the server, a session that is already running ends by the new number. Per-session snapshots of the end rule will remove this until they land.

## Answers and grading

Grading takes seconds, so it never happens inside a request. The browser sends the answer, gets a receipt at once, and asks for the grade later:

```
PUT  .../turns/{question_id}/answer   store the answer, queue grading, reply 200 with a receipt
GET  /v1/sessions/{id}/status         poll until no turn is "awaiting_grade"
GET  /v1/sessions/{id}                read the grades once, when polling is done
```

**Submitting an answer.** The body is an `Answer` (`transcript`, optional `words` with timings, and `duration` in seconds). The receipt holds only the question id and the turn's status, never the answer. The route is safe to repeat: the same body again answers 200 with the turn as it is now, while a different body for a question that already has an answer answers 409 `invalid_state`. A question that is not in the session, or a session that is not yours, answers 404. A first answer in a session that is not in progress also answers 409. The answer is validated against the shared limits (for example 600 seconds at most), so a bad body answers 422 before anything is stored.

**A turn's states.** `awaiting_answer`, then `awaiting_grade` once the answer is stored, then `graded` or `grading_failed`. Ending a session does not stop grading: answers already submitted are still graded, and the status route keeps reporting them.

**The status poll.** `GET /v1/sessions/{id}/status` returns the session's status and one entry per turn with its `question_id`, `status` and `grading_error`. It contains no question, answer, word timing or feedback text, so it is cheap to ask every few seconds. `grading_error` is `null` unless the turn failed.

**When grading fails.** The turn becomes `grading_failed` and keeps one short fixed sentence in `grading_error`, chosen by the kind of failure, for example "Grading took too long. Try again." or "The model was busy. Try again in a minute.". The sentence never repeats the answer, the prompt or the model's own error text. `POST .../regrade` then moves the turn back to `awaiting_grade`, clears the sentence and queues it again; it answers 202 because the grade is not ready yet. It works only on a failed turn: any other state answers 409 `invalid_state`, which also covers pressing Retry twice.

**The worker.** A small pool of background tasks does the grading. It is started and stopped with the app, and it stops before the model client and the session store close.

- Each turn is graded by one task at a time. A turn submitted again while it is queued or running is checked once more afterwards instead of being graded twice.
- At startup the worker queues every turn still `awaiting_grade`, so an answer stored just before a restart or crash is not lost. A job stopped at shutdown records nothing, and its turn stays `awaiting_grade` for the next start.
- A turn that was already graded, or whose data was deleted while it waited, is a normal outcome and not an error.
- `API_GRADING_WORKERS` (1 or 2, default 1) sets how many answers are graded at the same time.
- `API_GRADING_TIMEOUT_SECONDS` (default 120) is the longest one job may take, counting every model call it makes; past it the turn fails with the "took too long" sentence.
- The queue lives in the memory of one process, so run the API with `--workers 1`.

**Known limits.** If saving a finished grade fails because the database itself breaks, the turn stays `awaiting_grade` until the next start; there is no periodic re-queue yet. A grading job that ignored cancellation would delay shutdown until it finished.

## Errors and privacy

Failures use the shared `{"error": {"code", "message", "retryable", "details"}}` envelope. The `code` is stable for client handling; the `message` is for developers and never holds job text, an answer, a prompt or a token.

| Status | Codes | Meaning |
| ------ | ----- | ------- |
| 401 | `unauthorized` | No valid bearer token. |
| 404 | `not_found` | Missing, or somebody else's. The two are indistinguishable. |
| 409 | `invalid_state`, `preparation_locked`, `session_finished` | The request conflicts with the item's current state. |
| 413 | `context_too_large` | The prompt is larger than the model can read. |
| 422 | `invalid_request` | The body or parameters break a rule; nothing was stored. |
| 502 | `llm_unreachable`, `llm_server_error`, `llm_bad_response`, `llm_auth_failed`, `llm_rejected_request` | The model request failed. |
| 503 | `llm_rate_limited` | The model is rate limited; wait for `Retry-After`. |
| 504 | `llm_timeout` | The model took too long; the request can be retried. |
| 500 | `internal_error` | A bug. Only the error's class name is logged. |

Model failures map through the gateway's error classes; an unusable skill graph, question or grade maps to `llm_bad_response`. Grading failures are different: they happen in the background, so they are reported on the turn as `grading_error`, not as an HTTP error.

Logs hold outcomes and usage numbers only: the status and duration of a model call, and one line per grading job such as `grading outcome=graded reason=- duration_ms=812 model_calls=1 prompt_tokens=1034 completion_tokens=212`. They never hold prompts, job descriptions, resumes, answers, transcripts, model replies, tokens or token hashes.

## Settings

Settings come from environment variables, or from a `.env` file in the repository root or the folder the server starts from. `.env.example` lists them all with comments.

| Variable | Default | Meaning |
| -------- | ------- | ------- |
| `API_CORS_ORIGINS` | `http://localhost:5173` | Comma-separated browser origins allowed to call the API. |
| `API_DEV_ROUTES` | `false` | Registers the developer routes. Keep it off in deployed copies. |
| `API_ANON_RETENTION_DAYS` | `30` | Retention reported by `/v1/capabilities`. No purge runs yet. |
| `API_TURN_TIMEOUT_SECONDS` | `90` | Longest a request for the next question may take. |
| `API_GRADING_WORKERS` | `1` | Answers graded at the same time (1 or 2). |
| `API_GRADING_TIMEOUT_SECONDS` | `120` | Longest one grading job may take (above 0, at most 600). |
| `SESSION_STORE_PATH` | `data/session-store.sqlite3` | The SQLite file that holds all sessions. |
| `ENGINE_DEFAULT_QUESTION_COUNT` | `5` | Questions in an interview. |
| `LLM_BASE_URL`, `LLM_MODEL`, `LLM_API_KEY` | (required) | The model endpoint, its name and its key. |

## Development

```powershell
uv run pytest apps/api
```
