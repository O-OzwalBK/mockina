"""Tests for GET /v1/sessions/{id}/status, the light poll for grading progress."""

import asyncio
from typing import TYPE_CHECKING, Any
from uuid import UUID

import pytest
from contracts import Answer, Evaluation, MetricScore, Question
from fastapi.testclient import TestClient
from session_store import InMemorySessionStore

if TYPE_CHECKING:
    from conftest import Credentials, FakeGrader, FakeInterviewer

BODY = {
    "job_title": "Junior React Developer",
    "job_description": "Build interfaces with React and TypeScript.",
}
MISSING_ID = "00000000-0000-4000-8000-000000000000"

# Pretend the question and the answer carry something private, to prove the poll never shows it.
CANARY = "canary-private-text-91bc"
FAILURE_SENTENCE = "Grading took too long. Try again."


# Helpers


def make_session(client: TestClient, user: "Credentials") -> str:
    """Create a preparation and an empty session for the user, and return the session id."""
    created = client.post("/v1/preparations", json=BODY, headers=user.headers)
    started = client.post(f"/v1/preparations/{created.json()['id']}/sessions", headers=user.headers)
    assert started.status_code == 201, started.text
    return started.json()["id"]


def read_status(client: TestClient, user: "Credentials", session_id: str):
    """Call the route under test."""
    return client.get(f"/v1/sessions/{session_id}/status", headers=user.headers)


def add_turn(
    store: InMemorySessionStore, user: "Credentials", session_id: str, *, answered: bool
) -> Question:
    """Put one question in the session through the store, and answer it if asked to."""
    question = Question(text=f"What is a closure? {CANARY}", skill_id="javascript", difficulty=2)
    owner, session = user.user_id, UUID(session_id)
    asyncio.run(store.add_question(owner, session, question))
    if answered:
        answer = Answer(transcript=f"A function and its scope. {CANARY}", duration=9)
        asyncio.run(store.record_answer(owner, session, question.id, answer))
    return question


def grade(
    store: InMemorySessionStore, user: "Credentials", session_id: str, question: Question
) -> None:
    """Do what a worker does when grading succeeds."""
    metric = MetricScore(score=7, feedback=f"Fine. {CANARY}")
    evaluation = Evaluation(
        question_id=question.id,
        correctness=metric,
        depth=metric,
        clarity=metric,
        relevance=metric,
        summary="Add one concrete example.",
    )
    asyncio.run(store.record_evaluation(user.user_id, UUID(session_id), question.id, evaluation))


def fail(
    store: InMemorySessionStore, user: "Credentials", session_id: str, question: Question
) -> None:
    """Do what a worker does when grading fails."""
    asyncio.run(
        store.record_grading_failure(user.user_id, UUID(session_id), question.id, FAILURE_SENTENCE)
    )


# What the poll reports


def test_a_session_with_no_questions_reports_its_status_and_no_turns(
    client: TestClient, user: "Credentials"
):
    """Before the first question there is nothing to grade: an empty list, session in progress."""
    session_id = make_session(client, user)

    response = read_status(client, user, session_id)

    assert response.status_code == 200
    assert response.json() == {"session_status": "in_progress", "turns": []}


def test_every_turn_is_listed_in_order_with_its_own_status_and_failure_reason(
    client: TestClient, user: "Credentials", store: InMemorySessionStore
):
    """Each turn shows its status; only a failed one carries its short reason."""
    session_id = make_session(client, user)
    graded = add_turn(store, user, session_id, answered=True)
    grade(store, user, session_id, graded)
    failed = add_turn(store, user, session_id, answered=True)
    fail(store, user, session_id, failed)
    waiting = add_turn(store, user, session_id, answered=True)
    open_one = add_turn(store, user, session_id, answered=False)

    response = read_status(client, user, session_id)

    assert response.json()["turns"] == [
        {"question_id": str(graded.id), "status": "graded", "grading_error": None},
        {
            "question_id": str(failed.id),
            "status": "grading_failed",
            "grading_error": FAILURE_SENTENCE,
        },
        {"question_id": str(waiting.id), "status": "awaiting_grade", "grading_error": None},
        {"question_id": str(open_one.id), "status": "awaiting_answer", "grading_error": None},
    ]


def test_the_poll_shows_a_change_the_next_time_it_is_asked(
    client: TestClient, user: "Credentials", store: InMemorySessionStore
):
    """A turn that gets graded between two polls is reported as graded by the second one."""
    session_id = make_session(client, user)
    question = add_turn(store, user, session_id, answered=True)
    before = read_status(client, user, session_id).json()["turns"][0]["status"]

    grade(store, user, session_id, question)
    after = read_status(client, user, session_id).json()["turns"][0]["status"]

    assert (before, after) == ("awaiting_grade", "graded")


@pytest.mark.parametrize(
    ("ending", "expected"), [("complete", "completed"), ("abandon", "abandoned")]
)
def test_grading_is_still_reported_after_the_session_has_ended(
    client: TestClient,
    user: "Credentials",
    store: InMemorySessionStore,
    ending: str,
    expected: str,
):
    """An ended session reports its ending and the answers that are still waiting to be graded."""
    session_id = make_session(client, user)
    add_turn(store, user, session_id, answered=True)
    client.post(f"/v1/sessions/{session_id}/{ending}", headers=user.headers)

    body = read_status(client, user, session_id).json()

    assert body["session_status"] == expected
    assert [turn["status"] for turn in body["turns"]] == ["awaiting_grade"]


# What the poll must not show


def test_the_poll_holds_only_ids_and_statuses_and_never_the_private_text(
    client: TestClient, user: "Credentials", store: InMemorySessionStore
):
    """No question, answer, word timing or feedback appears, so polling often leaks nothing."""
    session_id = make_session(client, user)
    graded = add_turn(store, user, session_id, answered=True)
    grade(store, user, session_id, graded)
    add_turn(store, user, session_id, answered=True)

    response = read_status(client, user, session_id)
    body: dict[str, Any] = response.json()

    assert set(body) == {"session_status", "turns"}
    for turn in body["turns"]:
        assert set(turn) == {"question_id", "status", "grading_error"}
    assert CANARY not in response.text


def test_reading_the_poll_queues_nothing_and_calls_no_model(
    client: TestClient,
    user: "Credentials",
    store: InMemorySessionStore,
    interviewer: "FakeInterviewer",
    grader: "FakeGrader",
    llm,
):
    """The poll only reads: it never starts grading or asks for a question."""
    session_id = make_session(client, user)
    add_turn(store, user, session_id, answered=True)

    response = read_status(client, user, session_id)

    assert response.status_code == 200
    assert grader.submitted == []
    assert interviewer.calls == []
    assert llm.calls == []


# Who may ask


def test_another_users_session_looks_exactly_like_a_missing_one(
    client: TestClient, user: "Credentials", other_user: "Credentials"
):
    """The 404 for someone else's session equals the 404 for one that never existed."""
    theirs = make_session(client, other_user)

    foreign = read_status(client, user, theirs)
    missing = read_status(client, user, MISSING_ID)

    assert foreign.status_code == missing.status_code == 404
    assert foreign.json() == missing.json()
    assert missing.json()["error"]["code"] == "not_found"
    assert missing.json()["error"]["message"] == "The requested item was not found."


def test_an_id_that_is_not_a_uuid_is_refused(client: TestClient, user: "Credentials"):
    """A path that is not a UUID answers 422 instead of searching for it."""
    response = read_status(client, user, "not-a-uuid")

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_request"
