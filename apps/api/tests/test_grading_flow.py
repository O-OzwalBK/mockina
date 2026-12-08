"""End-to-end tests: answers go in through the routes and are graded by the real worker.

Everything runs for real except the model, which is a scripted fake: the real question source,
the real routes, the real grading worker and a real store. A test acts like the browser does. It
submits an answer, then polls the status route until grading settles.
"""

import asyncio
import json
import logging
import time
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from typing import Any, cast

import pytest
from api.grading import Grader
from api.main import create_app
from api.settings import ApiSettings
from fastapi.testclient import TestClient
from llm_gateway import LLMTimeoutError
from llm_gateway.interface import LLM
from llm_gateway.models import ChatMessage, Completion
from llm_gateway.testing import FakeLLM
from session_store import InMemorySessionStore
from skill_graph import InMemorySkillStore

JOB = {
    "job_title": "Junior React Developer",
    "job_description": "Build interfaces with React and TypeScript.",
}
QUESTION = "How would you decide between useState and useReducer in a component?"

# Pretend the answer carries something private, to prove it never leaks into a stored error,
# a reply or a log line.
CANARY = "canary-answer-text-5d21"
ANSWER = {"transcript": f"I would start with useState. {CANARY}", "duration": 11.0}

FAILURE_SENTENCE = "Grading took too long. Try again."


# Test doubles and helpers


@pytest.fixture(autouse=True)
def pinned_engine_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the interview length out of the machine's environment and .env files."""
    monkeypatch.setenv("ENGINE_DEFAULT_QUESTION_COUNT", "5")


class SlowLLM:
    """Wrap a model so every call pauses first, so a request can arrive while a job is running."""

    def __init__(self, llm: FakeLLM) -> None:
        """Wrap the scripted model."""
        self._llm = llm

    async def complete(
        self,
        messages: Sequence[ChatMessage],
        *,
        temperature: float = 0.2,
        max_output_tokens: int | None = None,
    ) -> Completion:
        """Pause briefly, then forward the call."""
        await asyncio.sleep(0.05)
        return await self._llm.complete(
            messages, temperature=temperature, max_output_tokens=max_output_tokens
        )


def extraction_reply() -> str:
    """A valid skill-extraction reply with three skills, used by the first question."""
    return json.dumps(
        {
            "categories": [
                {
                    "label": "React",
                    "skills": [
                        {"label": "hooks", "importance": 4, "difficulty": 2},
                        {"label": "suspense boundaries", "importance": 3, "difficulty": 3},
                        {"label": "state", "importance": 5, "difficulty": 3},
                    ],
                }
            ]
        }
    )


def grade_reply() -> Completion:
    """A valid grading reply from the model."""
    scores = {
        metric: {"score": 7, "feedback": "A clear start."}
        for metric in ("correctness", "depth", "clarity", "relevance")
    }
    return Completion(
        text=json.dumps({**scores, "summary": "Add one concrete example."}),
        model="fake-model",
        prompt_tokens=120,
        completion_tokens=45,
    )


@contextmanager
def running_api(
    llm: LLM,
    store: InMemorySessionStore,
    skill_store: InMemorySkillStore,
    grader: Grader | None = None,
) -> Generator[TestClient]:
    """Start the API with the real worker (unless a grader is given) and pinned settings."""
    settings = ApiSettings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        grading_workers=1,
        grading_timeout_seconds=30,
    )
    app = create_app(
        settings=settings, llm=llm, skill_store=skill_store, store=store, grader=grader
    )
    with TestClient(app) as client:
        yield client


def sign_up(client: TestClient) -> dict[str, str]:
    """Create an identity and return its Authorization header."""
    token = client.post("/v1/identity").json()["token"]
    return {"Authorization": f"Bearer {token}"}


def ask_first_question(client: TestClient, headers: dict[str, str]) -> tuple[str, str]:
    """Create a preparation and a session, ask the first question: (session_id, question_id)."""
    preparation = client.post("/v1/preparations", json=JOB, headers=headers).json()["id"]
    session_id = client.post(f"/v1/preparations/{preparation}/sessions", headers=headers).json()[
        "id"
    ]
    turn = client.post(f"/v1/sessions/{session_id}/turns", headers=headers)
    assert turn.status_code == 201, turn.text
    return session_id, turn.json()["question"]["id"]


def submit(client: TestClient, headers: dict[str, str], session_id: str, question_id: str):
    """Send the answer, as the browser does when the person stops speaking."""
    return client.put(
        f"/v1/sessions/{session_id}/turns/{question_id}/answer", json=ANSWER, headers=headers
    )


def wait_until_settled(
    client: TestClient, headers: dict[str, str], session_id: str
) -> dict[str, Any]:
    """Poll the status route until no turn awaits a grade. Fails the test after five seconds."""
    deadline = time.monotonic() + 5
    while True:
        body = client.get(f"/v1/sessions/{session_id}/status", headers=headers).json()
        if all(turn["status"] != "awaiting_grade" for turn in body["turns"]):
            return body
        assert time.monotonic() < deadline, "grading did not settle within five seconds"
        time.sleep(0.01)


def wait_until_worker_is_idle(client: TestClient) -> None:
    """Wait until the worker has finished every job, including writing its log line."""
    assert client.portal is not None
    grader = cast(Any, client.app).state.grader
    client.portal.call(asyncio.wait_for, grader.join(), 5)


def read_turn(client: TestClient, headers: dict[str, str], session_id: str) -> dict[str, Any]:
    """Read the session in full and return its only turn."""
    session = client.get(f"/v1/sessions/{session_id}", headers=headers).json()
    return session["turns"][0]


# The whole journey


def test_an_answer_is_graded_in_the_background_and_the_grade_can_be_read(
    store: InMemorySessionStore, skill_store: InMemorySkillStore
):
    """Submit, poll until graded, read the evaluation, end the session: the full happy path."""
    llm = FakeLLM(extraction_reply(), QUESTION, grade_reply())
    with running_api(llm, store, skill_store) as client:
        headers = sign_up(client)
        session_id, question_id = ask_first_question(client, headers)

        receipt = submit(client, headers, session_id, question_id)
        status = wait_until_settled(client, headers, session_id)
        turn = read_turn(client, headers, session_id)
        summary = client.post(f"/v1/sessions/{session_id}/complete", headers=headers).json()

    assert receipt.json() == {"question_id": question_id, "status": "awaiting_grade"}
    assert [t["status"] for t in status["turns"]] == ["graded"]
    assert turn["status"] == "graded"
    assert turn["evaluation"]["summary"] == "Add one concrete example."
    assert turn["evaluation"]["correctness"]["score"] == 7
    assert turn["grading_error"] is None
    assert summary["turns_graded"] == 1
    assert len(llm.calls) == 3


def test_a_failed_grade_is_explained_and_a_regrade_turns_it_into_a_grade(
    store: InMemorySessionStore, skill_store: InMemorySkillStore
):
    """The model times out: the turn fails with a safe sentence, and Retry then succeeds."""
    llm = FakeLLM(extraction_reply(), QUESTION, LLMTimeoutError("scripted"), grade_reply())
    with running_api(llm, store, skill_store) as client:
        headers = sign_up(client)
        session_id, question_id = ask_first_question(client, headers)
        submit(client, headers, session_id, question_id)

        failed = wait_until_settled(client, headers, session_id)
        retry = client.post(
            f"/v1/sessions/{session_id}/turns/{question_id}/regrade", headers=headers
        )
        settled = wait_until_settled(client, headers, session_id)
        turn = read_turn(client, headers, session_id)

    assert failed["turns"][0]["status"] == "grading_failed"
    assert failed["turns"][0]["grading_error"] == FAILURE_SENTENCE
    assert retry.status_code == 202
    assert retry.json()["status"] == "awaiting_grade"
    assert settled["turns"][0]["status"] == "graded"
    assert turn["evaluation"]["summary"] == "Add one concrete example."
    assert turn["grading_error"] is None
    assert len(llm.calls) == 4


# Repeats, endings and restarts


def test_sending_the_same_answer_many_times_grades_it_once(
    store: InMemorySessionStore, skill_store: InMemorySkillStore
):
    """A nervous client repeating the upload never costs a second model call for grading."""
    llm = FakeLLM(extraction_reply(), QUESTION, grade_reply())
    with running_api(SlowLLM(llm), store, skill_store) as client:
        headers = sign_up(client)
        session_id, question_id = ask_first_question(client, headers)

        replies = [submit(client, headers, session_id, question_id) for _ in range(3)]
        status = wait_until_settled(client, headers, session_id)
        # Wait for any repeat the worker queued behind the first job, so the count is final.
        wait_until_worker_is_idle(client)

    assert [reply.status_code for reply in replies] == [200, 200, 200]
    assert status["turns"][0]["status"] == "graded"
    assert len(llm.calls) == 3


def test_ending_the_session_does_not_stop_the_grading_of_its_answers(
    store: InMemorySessionStore, skill_store: InMemorySkillStore
):
    """Complete the session right after answering: the grade still arrives."""
    llm = FakeLLM(extraction_reply(), QUESTION, grade_reply())
    with running_api(SlowLLM(llm), store, skill_store) as client:
        headers = sign_up(client)
        session_id, question_id = ask_first_question(client, headers)
        submit(client, headers, session_id, question_id)

        client.post(f"/v1/sessions/{session_id}/complete", headers=headers)
        status = wait_until_settled(client, headers, session_id)

    assert status["session_status"] == "completed"
    assert status["turns"][0]["status"] == "graded"


def test_an_answer_submitted_before_a_restart_is_graded_after_it(
    store: InMemorySessionStore, skill_store: InMemorySkillStore, grader
):
    """A server that stops with an answer waiting grades it at the next start."""
    first_run = FakeLLM(extraction_reply(), QUESTION)
    with running_api(first_run, store, skill_store, grader=grader) as client:
        headers = sign_up(client)
        session_id, question_id = ask_first_question(client, headers)
        submit(client, headers, session_id, question_id)
        waiting = client.get(f"/v1/sessions/{session_id}/status", headers=headers).json()

    second_run = FakeLLM(grade_reply())
    with running_api(second_run, store, skill_store) as client:
        settled = wait_until_settled(client, headers, session_id)

    assert waiting["turns"][0]["status"] == "awaiting_grade"
    assert settled["turns"][0]["status"] == "graded"
    assert len(second_run.calls) == 1


# Nothing private escapes


def test_an_error_that_holds_the_answer_never_reaches_the_stored_sentence_the_poll_or_the_logs(
    store: InMemorySessionStore,
    skill_store: InMemorySkillStore,
    caplog: pytest.LogCaptureFixture,
):
    """Even when the model's error text repeats the answer, only the fixed sentence is kept."""
    caplog.set_level(logging.DEBUG)
    llm = FakeLLM(extraction_reply(), QUESTION, LLMTimeoutError(f"gave up on: {CANARY}"))
    with running_api(llm, store, skill_store) as client:
        headers = sign_up(client)
        session_id, question_id = ask_first_question(client, headers)
        receipt = submit(client, headers, session_id, question_id)
        status = client.get(f"/v1/sessions/{session_id}/status", headers=headers)
        settled = wait_until_settled(client, headers, session_id)
        wait_until_worker_is_idle(client)
        stored = read_turn(client, headers, session_id)

    assert settled["turns"][0]["grading_error"] == FAILURE_SENTENCE
    assert stored["grading_error"] == FAILURE_SENTENCE
    assert CANARY not in receipt.text
    assert CANARY not in status.text
    assert CANARY not in json.dumps(settled)
    assert CANARY not in caplog.text
    # The capture worked: the worker did log its one line about the failed job.
    outcomes = [r.getMessage() for r in caplog.records if r.name == "api.grading"]
    assert any(
        line.startswith("grading outcome=failed reason=LLMTimeoutError") for line in outcomes
    )
