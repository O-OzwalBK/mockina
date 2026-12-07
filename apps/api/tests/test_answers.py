"""Tests for submitting an answer and for asking for a failed grade to be tried again."""

import asyncio
import logging
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

import pytest
from contracts import Evaluation, MetricScore, Question
from contracts.transcript import MAX_TRANSCRIPT_LENGTH
from fastapi.testclient import TestClient
from session_store import AwaitingGrade, InMemorySessionStore

if TYPE_CHECKING:
    from conftest import Credentials, FakeGrader, FakeInterviewer

JOB = {
    "job_title": "Junior React Developer",
    "job_description": "Build User interfaces with React and TypeScript.",
}

# Pretend the answer carries something private, to prove it never leaks into a reply or a log.
CANARY = "canary-answer-text-7f3a"

ANSWER: dict[str, Any] = {
    "transcript": f"I would cache it with useMemo. {CANARY}",
    "words": [{"word": "useMemo", "start": 0.5, "end": 1.0}],
    "duration": 12.5,
}

FAILURE_SENTENCE = "Grading took too long. Try again."


# Helpers


def open_question(
    client: TestClient, credentials: "Credentials", interviewer: "FakeInterviewer"
) -> tuple[str, str]:
    """Start a session and ask its first question. Returns (session_id, question_id)."""
    interviewer.add(Question(text="How do React hooks work?", skill_id="react-hooks", difficulty=2))
    created = client.post("/v1/preparations", json=JOB, headers=credentials.headers)
    started = client.post(
        f"/v1/preparations/{created.json()['id']}/sessions", headers=credentials.headers
    )
    session_id = started.json()["id"]
    asked = client.post(f"/v1/sessions/{session_id}/turns", headers=credentials.headers)
    return session_id, asked.json()["question"]["id"]


def put_answer(
    client: TestClient,
    credentials: "Credentials",
    session_id: str,
    question_id: str,
    body: Any = ANSWER,
):
    """Call the answer route."""
    return client.put(
        f"/v1/sessions/{session_id}/turns/{question_id}/answer",
        json=body,
        headers=credentials.headers,
    )


def regrade(client: TestClient, credentials: "Credentials", session_id: str, question_id: str):
    """Call the regrade route."""
    return client.post(
        f"/v1/sessions/{session_id}/turns/{question_id}/regrade", headers=credentials.headers
    )


def job_for(credentials: "Credentials", session_id: str, question_id: str) -> AwaitingGrade:
    """The grading job the routes should hand to the grader for this turn."""
    return AwaitingGrade(
        user_id=credentials.user_id,
        session_id=UUID(session_id),
        question_id=UUID(question_id),
    )


def stored_turn(
    client: TestClient, credentials: "Credentials", session_id: str, question_id: str
) -> dict[str, Any]:
    """Read the turn back through the public API."""
    session = client.get(f"/v1/sessions/{session_id}", headers=credentials.headers).json()
    return next(turn for turn in session["turns"] if turn["question"]["id"] == question_id)


def fail_grading(
    store: InMemorySessionStore, credentials: "Credentials", session_id: str, question_id: str
) -> None:
    """Do what a worker does when grading fails: move the turn to grading_failed."""
    asyncio.run(
        store.record_grading_failure(
            credentials.user_id, UUID(session_id), UUID(question_id), FAILURE_SENTENCE
        )
    )


def finish_grading(
    store: InMemorySessionStore, credentials: "Credentials", session_id: str, question_id: str
) -> None:
    """Do what a worker does when grading succeeds: move the turn to graded."""
    metric = MetricScore(score=7, feedback="Fine.")
    evaluation = Evaluation(
        question_id=UUID(question_id),
        correctness=metric,
        depth=metric,
        clarity=metric,
        relevance=metric,
        summary="Add one concrete example.",
    )
    asyncio.run(
        store.record_evaluation(
            credentials.user_id, UUID(session_id), UUID(question_id), evaluation
        )
    )


def assert_item_not_found(response) -> None:
    """Check for the store's 404, not the plain 404 of a route that does not exist."""
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"
    assert response.json()["error"]["message"] == "The requested item was not found."


# Submitting an answer


def test_an_answer_is_stored_and_a_receipt_comes_back_at_once(
    client: TestClient, user: "Credentials", interviewer: "FakeInterviewer"
):
    """The route stores the answer, moves the turn to awaiting_grade and does not wait to grade."""
    session_id, question_id = open_question(client, user, interviewer)

    response = put_answer(client, user, session_id, question_id)

    assert response.status_code == 200
    turn = stored_turn(client, user, session_id, question_id)
    assert turn["status"] == "awaiting_grade"
    assert turn["answer"] == {**ANSWER, "words": [{"word": "useMemo", "start": 0.5, "end": 1.0}]}


def test_the_receipt_names_the_question_and_its_status_and_nothing_else(
    client: TestClient, user: "Credentials", interviewer: "FakeInterviewer"
):
    """The receipt never repeats the answer, so the reply to the upload holds no private text."""
    session_id, question_id = open_question(client, user, interviewer)

    response = put_answer(client, user, session_id, question_id)

    assert response.json() == {"question_id": question_id, "status": "awaiting_grade"}


def test_a_stored_answer_is_handed_to_the_grader_once(
    client: TestClient,
    user: "Credentials",
    interviewer: "FakeInterviewer",
    grader: "FakeGrader",
):
    """Storing an answer queues exactly one grading job, for that user, session and question."""
    session_id, question_id = open_question(client, user, interviewer)

    put_answer(client, user, session_id, question_id)

    assert grader.submitted == [job_for(user, session_id, question_id)]


def test_an_empty_transcript_is_a_valid_answer(
    client: TestClient,
    user: "Credentials",
    interviewer: "FakeInterviewer",
    grader: "FakeGrader",
):
    """Staying silent is an answer: an empty transcript is stored and graded like any other."""
    session_id, question_id = open_question(client, user, interviewer)

    response = put_answer(client, user, session_id, question_id, {"transcript": "", "duration": 3})

    assert response.status_code == 200
    assert len(grader.submitted) == 1


# Sending the same answer again


def test_the_same_answer_again_gets_the_same_receipt_and_stores_nothing_new(
    client: TestClient, user: "Credentials", interviewer: "FakeInterviewer"
):
    """A client that retries after a lost reply gets 200 and the same receipt, not an error."""
    session_id, question_id = open_question(client, user, interviewer)
    first = put_answer(client, user, session_id, question_id)
    stored_before = stored_turn(client, user, session_id, question_id)

    again = put_answer(client, user, session_id, question_id)

    assert again.status_code == 200
    assert again.json() == first.json()
    assert stored_turn(client, user, session_id, question_id) == stored_before


def test_the_same_answer_again_queues_the_waiting_turn_again(
    client: TestClient,
    user: "Credentials",
    interviewer: "FakeInterviewer",
    grader: "FakeGrader",
):
    """A turn still awaiting a grade is handed over again, which rescues one the worker missed."""
    session_id, question_id = open_question(client, user, interviewer)
    put_answer(client, user, session_id, question_id)

    put_answer(client, user, session_id, question_id)

    assert grader.submitted == [job_for(user, session_id, question_id)] * 2


def test_the_same_answer_after_grading_failed_is_not_queued_again(
    client: TestClient,
    user: "Credentials",
    store: InMemorySessionStore,
    interviewer: "FakeInterviewer",
    grader: "FakeGrader",
):
    """A failed turn is retried only through regrade, so repeating the answer does not retry it."""
    session_id, question_id = open_question(client, user, interviewer)
    put_answer(client, user, session_id, question_id)
    fail_grading(store, user, session_id, question_id)
    grader.submitted.clear()

    response = put_answer(client, user, session_id, question_id)

    assert response.status_code == 200
    assert response.json()["status"] == "grading_failed"
    assert grader.submitted == []


def test_the_same_answer_after_grading_is_not_queued_again(
    client: TestClient,
    user: "Credentials",
    store: InMemorySessionStore,
    interviewer: "FakeInterviewer",
    grader: "FakeGrader",
):
    """A graded turn is finished: repeating its answer only reports that it is graded."""
    session_id, question_id = open_question(client, user, interviewer)
    put_answer(client, user, session_id, question_id)
    finish_grading(store, user, session_id, question_id)
    grader.submitted.clear()

    response = put_answer(client, user, session_id, question_id)

    assert response.status_code == 200
    assert response.json()["status"] == "graded"
    assert grader.submitted == []


def test_a_different_answer_to_an_answered_question_is_refused_and_changes_nothing(
    client: TestClient,
    user: "Credentials",
    interviewer: "FakeInterviewer",
    grader: "FakeGrader",
):
    """An answer cannot be replaced: another body answers 409 and the stored answer stays."""
    session_id, question_id = open_question(client, user, interviewer)
    put_answer(client, user, session_id, question_id)
    stored_before = stored_turn(client, user, session_id, question_id)
    grader.submitted.clear()

    response = put_answer(
        client, user, session_id, question_id, {"transcript": "A different answer.", "duration": 4}
    )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "invalid_state"
    assert stored_turn(client, user, session_id, question_id) == stored_before
    assert grader.submitted == []


# Answers that cannot be accepted


def test_an_unknown_question_is_not_found(
    client: TestClient,
    user: "Credentials",
    interviewer: "FakeInterviewer",
    grader: "FakeGrader",
):
    """A question id that is not in the session answers 404 and queues nothing."""
    session_id, _ = open_question(client, user, interviewer)

    response = put_answer(client, user, session_id, str(uuid4()))

    assert_item_not_found(response)
    assert grader.submitted == []


def test_an_unknown_session_is_not_found(
    client: TestClient, user: "Credentials", grader: "FakeGrader"
):
    """A session id nobody created answers 404 and queues nothing."""
    response = put_answer(client, user, str(uuid4()), str(uuid4()))

    assert_item_not_found(response)
    assert grader.submitted == []


def test_a_question_of_another_session_is_not_found_in_this_one(
    client: TestClient,
    user: "Credentials",
    interviewer: "FakeInterviewer",
    grader: "FakeGrader",
):
    """A question answers only inside its own session, even for the same user."""
    _, question_of_first = open_question(client, user, interviewer)
    second_session, _ = open_question(client, user, interviewer)

    response = put_answer(client, user, second_session, question_of_first)

    assert_item_not_found(response)
    assert grader.submitted == []


def test_another_users_turn_cannot_be_answered_and_looks_like_a_missing_one(
    client: TestClient,
    user: "Credentials",
    other_user: "Credentials",
    interviewer: "FakeInterviewer",
    grader: "FakeGrader",
):
    """Answering somebody else's question gives 404 and leaves their turn untouched."""
    session_id, question_id = open_question(client, user, interviewer)

    response = put_answer(client, other_user, session_id, question_id)

    assert_item_not_found(response)
    assert grader.submitted == []
    assert stored_turn(client, user, session_id, question_id)["status"] == "awaiting_answer"


def test_a_first_answer_in_a_session_that_is_not_in_progress_is_refused(
    client: TestClient,
    user: "Credentials",
    interviewer: "FakeInterviewer",
    grader: "FakeGrader",
):
    """An abandoned session takes no new answers: 409 invalid_state, nothing queued."""
    session_id, question_id = open_question(client, user, interviewer)
    client.post(f"/v1/sessions/{session_id}/abandon", headers=user.headers)

    response = put_answer(client, user, session_id, question_id)

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "invalid_state"
    assert grader.submitted == []


INVALID_BODIES = [
    pytest.param({"transcript": "An answer."}, id="no-duration"),
    pytest.param({"duration": 5}, id="no-transcript"),
    pytest.param({"transcript": "An answer.", "duration": -1}, id="negative-duration"),
    pytest.param({"transcript": "An answer.", "duration": 601}, id="over-ten-minutes"),
    pytest.param(
        {"transcript": "x" * (MAX_TRANSCRIPT_LENGTH + 1), "duration": 5}, id="transcript-too-long"
    ),
    pytest.param(
        {
            "transcript": "An answer.",
            "duration": 5,
            "words": [
                {"word": "second", "start": 2.0, "end": 3.0},
                {"word": "first", "start": 1.0, "end": 1.5},
            ],
        },
        id="words-out-of-order",
    ),
    pytest.param(
        {
            "transcript": "An answer.",
            "duration": 5,
            "words": [{"word": "backwards", "start": 2.0, "end": 1.0}],
        },
        id="word-ends-before-it-starts",
    ),
    pytest.param("just some text", id="not-an-object"),
]


@pytest.mark.parametrize("body", INVALID_BODIES)
def test_an_invalid_answer_body_is_refused_before_anything_is_stored(
    client: TestClient,
    user: "Credentials",
    interviewer: "FakeInterviewer",
    grader: "FakeGrader",
    body: Any,
):
    """A body that breaks the Answer rules answers 422, keeps the turn open and queues nothing."""
    session_id, question_id = open_question(client, user, interviewer)

    response = put_answer(client, user, session_id, question_id, body)

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_request"
    assert stored_turn(client, user, session_id, question_id)["status"] == "awaiting_answer"
    assert grader.submitted == []


def test_ids_that_are_not_uuids_are_refused(client: TestClient, user: "Credentials"):
    """A path that is not made of UUIDs answers 422 instead of searching for it."""
    response = client.put(
        "/v1/sessions/not-a-uuid/turns/also-not/answer", json=ANSWER, headers=user.headers
    )

    assert response.status_code == 422


# Trying a failed grade again


def test_regrade_moves_a_failed_turn_back_to_awaiting_grade_and_queues_it(
    client: TestClient,
    user: "Credentials",
    store: InMemorySessionStore,
    interviewer: "FakeInterviewer",
    grader: "FakeGrader",
):
    """Regrade answers 202 with the turn reset to awaiting_grade, error cleared, answer kept."""
    session_id, question_id = open_question(client, user, interviewer)
    put_answer(client, user, session_id, question_id)
    fail_grading(store, user, session_id, question_id)
    grader.submitted.clear()

    response = regrade(client, user, session_id, question_id)

    assert response.status_code == 202
    body = response.json()
    assert body["question"]["id"] == question_id
    assert body["status"] == "awaiting_grade"
    assert body["grading_error"] is None
    assert body["answer"]["transcript"] == ANSWER["transcript"]
    assert stored_turn(client, user, session_id, question_id)["status"] == "awaiting_grade"
    assert grader.submitted == [job_for(user, session_id, question_id)]


def test_a_second_regrade_in_a_row_is_refused(
    client: TestClient,
    user: "Credentials",
    store: InMemorySessionStore,
    interviewer: "FakeInterviewer",
    grader: "FakeGrader",
):
    """Pressing Retry twice queues the turn once: the second press finds it no longer failed."""
    session_id, question_id = open_question(client, user, interviewer)
    put_answer(client, user, session_id, question_id)
    fail_grading(store, user, session_id, question_id)
    grader.submitted.clear()
    regrade(client, user, session_id, question_id)

    second = regrade(client, user, session_id, question_id)

    assert second.status_code == 409
    assert second.json()["error"]["code"] == "invalid_state"
    assert len(grader.submitted) == 1


@pytest.mark.parametrize("state", ["awaiting_answer", "awaiting_grade", "graded"])
def test_regrade_works_only_on_a_failed_turn(
    client: TestClient,
    user: "Credentials",
    store: InMemorySessionStore,
    interviewer: "FakeInterviewer",
    grader: "FakeGrader",
    state: str,
):
    """A turn that has not failed answers 409 invalid_state, stays as it was and is not queued."""
    session_id, question_id = open_question(client, user, interviewer)
    if state != "awaiting_answer":
        put_answer(client, user, session_id, question_id)
    if state == "graded":
        finish_grading(store, user, session_id, question_id)
    grader.submitted.clear()
    stored_before = stored_turn(client, user, session_id, question_id)

    response = regrade(client, user, session_id, question_id)

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "invalid_state"
    assert stored_turn(client, user, session_id, question_id) == stored_before
    assert grader.submitted == []


def test_regrade_of_an_unknown_question_is_not_found(
    client: TestClient,
    user: "Credentials",
    interviewer: "FakeInterviewer",
    grader: "FakeGrader",
):
    """A question id that is not in the session answers 404 and queues nothing."""
    session_id, _ = open_question(client, user, interviewer)

    response = regrade(client, user, session_id, str(uuid4()))

    assert_item_not_found(response)
    assert grader.submitted == []


def test_another_users_failed_turn_cannot_be_regraded(
    client: TestClient,
    user: "Credentials",
    other_user: "Credentials",
    store: InMemorySessionStore,
    interviewer: "FakeInterviewer",
    grader: "FakeGrader",
):
    """Retrying somebody else's failed turn gives 404 and leaves it failed."""
    session_id, question_id = open_question(client, user, interviewer)
    put_answer(client, user, session_id, question_id)
    fail_grading(store, user, session_id, question_id)
    grader.submitted.clear()

    response = regrade(client, other_user, session_id, question_id)

    assert_item_not_found(response)
    assert grader.submitted == []
    assert stored_turn(client, user, session_id, question_id)["status"] == "grading_failed"


# Nothing private in replies or logs


def test_no_reply_or_log_line_repeats_the_answer(
    client: TestClient,
    user: "Credentials",
    store: InMemorySessionStore,
    interviewer: "FakeInterviewer",
    caplog: pytest.LogCaptureFixture,
):
    """Whatever the outcome (stored, repeated, refused, invalid, retried), nothing leaks."""
    caplog.set_level(logging.DEBUG)
    session_id, question_id = open_question(client, user, interviewer)
    replies = [
        put_answer(client, user, session_id, question_id),
        put_answer(client, user, session_id, question_id),
        put_answer(client, user, session_id, question_id, {"transcript": CANARY, "duration": 4}),
        put_answer(client, user, session_id, question_id, {"transcript": CANARY, "duration": -1}),
    ]
    for reply in replies:
        assert CANARY not in reply.text

    # A retry reply is a whole turn, so it legitimately holds the answer; only the log may not.
    fail_grading(store, user, session_id, question_id)
    regrade(client, user, session_id, question_id)
    assert CANARY not in caplog.text
