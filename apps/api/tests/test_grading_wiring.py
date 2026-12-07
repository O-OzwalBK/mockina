"""Tests for how the API builds, shares, starts and stops its grading worker."""

import asyncio
from typing import ClassVar
from uuid import uuid4

import pytest
from api.dependencies import get_grader
from api.grading import Grader, GradingWorker
from api.main import create_app
from api.settings import ApiSettings
from contracts import Answer, PreparationCreate, Question, TurnStatus
from fastapi import Depends
from fastapi.testclient import TestClient
from llm_gateway import LLM, LLMTimeoutError
from llm_gateway.testing import FakeLLM
from session_store import AwaitingGrade, InMemorySessionStore, SessionStore, SQLiteSessionStore


class RecordingWorker(GradingWorker):
    """A real worker that notes what it was built with and when it started and stopped.

    `built` and `timeline` are shared by every instance, and the `recording` fixture empties
    them before each test. `timeline` also receives "store closed" in the shutdown-order tests,
    so one list shows what happened first.
    """

    built: ClassVar[list["RecordingWorker"]] = []
    timeline: ClassVar[list[str]] = []

    def __init__(
        self, store: SessionStore, llm: LLM, *, workers: int, timeout_seconds: float
    ) -> None:
        """Build a normal worker and remember the four things it was given."""
        super().__init__(store, llm, workers=workers, timeout_seconds=timeout_seconds)
        self.given_store = store
        self.given_llm = llm
        self.given_workers = workers
        self.given_timeout_seconds = timeout_seconds
        self.built.append(self)

    async def start(self) -> None:
        """Start for real, then note it."""
        await super().start()
        self.timeline.append("worker started")

    async def stop(self) -> None:
        """Stop for real, then note it."""
        await super().stop()
        self.timeline.append("worker stopped")


class WorkerThatCannotStart(RecordingWorker):
    """A worker whose start fails, to see what the API does when grading cannot come up."""

    async def start(self) -> None:
        """Refuse to start."""
        raise RuntimeError("cannot start")


@pytest.fixture
def recording(monkeypatch: pytest.MonkeyPatch) -> type[RecordingWorker]:
    """Make the API build `RecordingWorker` instead of `GradingWorker`, with clean lists."""
    RecordingWorker.built = []
    RecordingWorker.timeline = []
    monkeypatch.setattr("api.main.GradingWorker", RecordingWorker)
    return RecordingWorker


def build_app(
    *,
    store: SessionStore | None = None,
    llm: LLM | None = None,
    grader: Grader | None = None,
    workers: int = 1,
    timeout_seconds: float = 120,
):
    """An API with pinned settings (no .env, no environment) and a test model."""
    settings = ApiSettings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        grading_workers=workers,
        grading_timeout_seconds=timeout_seconds,
    )
    return create_app(
        settings=settings,
        llm=llm if llm is not None else FakeLLM(),
        store=store,
        grader=grader,
    )


async def leave_a_turn_waiting(store: InMemorySessionStore) -> AwaitingGrade:
    """Store an answered turn that nobody has graded, as a stopped server would leave it."""
    user = await store.create_user(f"hash-{uuid4()}")
    preparation = await store.create_preparation(
        user.id, PreparationCreate(job_title="Junior React Developer", job_description="Build UIs.")
    )
    session = await store.create_session(user.id, preparation.id)
    question = Question(
        text="How do you avoid needless re-renders?", skill_id="react", difficulty=2
    )
    await store.add_question(user.id, session.id, question)
    await store.record_answer(
        user.id, session.id, question.id, Answer(transcript="I would use useMemo.", duration=9.0)
    )
    return AwaitingGrade(user_id=user.id, session_id=session.id, question_id=question.id)


# Which grader the routes get


def test_an_injected_grader_is_the_one_the_dependency_returns(grader: Grader):
    """A grader passed to create_app is the one routes receive through get_grader."""
    app = build_app(store=InMemorySessionStore(), grader=grader)

    @app.get("/same-grader")
    def same_grader(found: Grader = Depends(get_grader)) -> dict[str, bool]:
        return {"same": found is grader}

    with TestClient(app) as client:
        response = client.get("/same-grader")

    assert response.json() == {"same": True}


def test_an_injected_grader_means_no_worker_is_built_or_started(
    recording: type[RecordingWorker], grader: Grader
):
    """A test that supplies its own grader never gets a real worker, so nothing grades behind it."""
    with TestClient(build_app(store=InMemorySessionStore(), grader=grader)):
        pass

    assert recording.built == []
    assert recording.timeline == []


# The worker the API builds for itself


def test_without_an_injected_grader_one_worker_is_built_from_the_settings_and_shared(
    recording: type[RecordingWorker],
):
    """With no grader given, startup builds one worker with the pool size and deadline set."""
    app = build_app(store=InMemorySessionStore(), workers=2, timeout_seconds=7)

    with TestClient(app):
        assert len(recording.built) == 1
        worker = recording.built[0]
        assert app.state.grader is worker
        assert worker.given_workers == 2
        assert worker.given_timeout_seconds == 7


def test_the_worker_is_built_with_the_apps_own_store_and_model(recording: type[RecordingWorker]):
    """The worker reads and writes the same store and calls the same model as the routes do."""
    store = InMemorySessionStore()
    llm = FakeLLM()

    with TestClient(build_app(store=store, llm=llm)):
        worker = recording.built[0]

    assert worker.given_store is store
    assert worker.given_llm is llm


def test_the_worker_is_started_with_the_app_and_stopped_when_it_ends(
    recording: type[RecordingWorker],
):
    """Grading runs exactly as long as the API does: started at startup, stopped at shutdown."""
    with TestClient(build_app(store=InMemorySessionStore())):
        assert recording.timeline == ["worker started"]

    assert recording.timeline == ["worker started", "worker stopped"]


def test_a_started_worker_grades_a_turn_that_an_earlier_run_left_waiting(
    recording: type[RecordingWorker],
):
    """Startup queues every turn still awaiting a grade, so a restart loses no answers."""
    store = InMemorySessionStore()
    job = asyncio.run(leave_a_turn_waiting(store))
    # The scripted failure ends the grading without a valid model reply, which keeps this test
    # about the wiring and not about the evaluator's prompts.
    llm = FakeLLM(LLMTimeoutError("scripted"))
    app = build_app(store=store, llm=llm)

    with TestClient(app) as client:
        assert client.portal is not None
        client.portal.call(asyncio.wait_for, app.state.grader.join(), 5)

    session = asyncio.run(store.get_session(job.user_id, job.session_id))
    assert session is not None
    assert session.turns[0].status == TurnStatus.GRADING_FAILED
    assert len(llm.calls) == 1


# Shutting down


def test_the_worker_stops_before_the_store_the_api_opened_is_closed(
    recording: type[RecordingWorker], monkeypatch: pytest.MonkeyPatch
):
    """A job still running at shutdown must be stopped before the database under it closes."""
    real_close = SQLiteSessionStore.close

    def note_close(self: SQLiteSessionStore) -> None:
        RecordingWorker.timeline.append("store closed")
        real_close(self)

    monkeypatch.setattr(SQLiteSessionStore, "close", note_close)

    with TestClient(build_app()):
        pass

    assert recording.timeline == ["worker started", "worker stopped", "store closed"]


def test_a_worker_that_cannot_start_stops_the_api_and_the_opened_store_is_still_closed(
    recording: type[RecordingWorker], monkeypatch: pytest.MonkeyPatch
):
    """If grading cannot come up the API does not start half-working, and nothing is left open."""
    real_close = SQLiteSessionStore.close

    def note_close(self: SQLiteSessionStore) -> None:
        RecordingWorker.timeline.append("store closed")
        real_close(self)

    monkeypatch.setattr(SQLiteSessionStore, "close", note_close)
    monkeypatch.setattr("api.main.GradingWorker", WorkerThatCannotStart)

    with pytest.raises(RuntimeError, match="cannot start"):
        with TestClient(build_app()):
            pass

    assert "worker started" not in recording.timeline
    assert recording.timeline[-1] == "store closed"
