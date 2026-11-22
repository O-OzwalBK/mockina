"""Tests for the grading worker: it turns each submitted answer into a stored grade."""

import asyncio
import json
import logging
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from uuid import UUID, uuid4

import pytest
from api.grading import GradingWorker
from api.grading_errors import GRADING_ERROR_MESSAGES, UNEXPECTED_GRADING_ERROR
from contracts import Answer, Evaluation, PreparationCreate, Question, Turn, TurnStatus
from llm_gateway import ChatMessage, Completion, LLMServerError, LLMTimeoutError
from llm_gateway.testing import FakeLLM
from session_store import AwaitingGrade, InMemorySessionStore

JOB_TITLE = "Junior React Developer"
JOB_DESCRIPTION = "Build user interfaces with React. job-description-marker-5d2e"
QUESTION_TEXT = "How do you avoid needless re-renders in React?"
TRANSCRIPT = "I would cache the result with useMemo. transcript-marker-81c4"
FEEDBACK = "feedback-marker-33af"
# Pretend an error's own text carries something private, to prove it is never stored or logged.
PRIVATE = "private-error-text-90b1"


@pytest.fixture
def anyio_backend():
    """Run these asynchronous tests on asyncio only."""
    return "asyncio"


# Test doubles and helpers


def grade_reply() -> Completion:
    """A valid grading reply from the model, with token counts so usage can be logged."""
    scores = {
        metric: {"score": 7, "feedback": FEEDBACK}
        for metric in ("correctness", "depth", "clarity", "relevance")
    }
    return Completion(
        text=json.dumps({**scores, "summary": "Add one concrete example."}),
        model="fake-model",
        prompt_tokens=120,
        completion_tokens=45,
    )


class GatedLLM:
    """A model whose replies wait until the test opens a gate, and which counts who is waiting."""

    def __init__(self, outcome: Completion | BaseException | None = None) -> None:
        """Start with the gate closed and nobody inside.

        Once the gate opens, a call returns `outcome` (a valid grade if none is given) or, if
        it is an exception, raises it.
        """
        self._outcome = grade_reply() if outcome is None else outcome
        self.gate = asyncio.Event()
        self.calls = 0
        """How many calls have been made, finished or not."""
        self.inside = 0
        """How many calls are waiting at the gate right now."""
        self.most_inside = 0
        """The most calls that were ever waiting at the gate at the same time."""
        self.interrupted = 0
        """How many waiting calls were cancelled before the gate opened."""

    async def complete(
        self,
        messages: Sequence[ChatMessage],
        *,
        temperature: float = 0.2,
        max_output_tokens: int | None = None,
    ) -> Completion:
        """Wait at the gate, then return or raise the chosen outcome."""
        self.calls += 1
        self.inside += 1
        self.most_inside = max(self.most_inside, self.inside)
        try:
            await self.gate.wait()
        except asyncio.CancelledError:
            self.interrupted += 1
            raise
        finally:
            self.inside -= 1
        if isinstance(self._outcome, BaseException):
            raise self._outcome
        return self._outcome

    async def wait_until_inside(self, count: int) -> None:
        """Let other tasks run until `count` calls are waiting; fail rather than hang."""

        async def poll() -> None:
            while self.inside < count:
                await asyncio.sleep(0)

        await asyncio.wait_for(poll(), timeout=5)


class RetryWhileSavingFailureStore(InMemorySessionStore):
    """A store where the person presses Retry at the exact moment a failure is being saved."""

    worker: GradingWorker | None = None
    """Set by the test: the worker that receives the Retry."""

    async def record_grading_failure(
        self, user_id: UUID, session_id: UUID, question_id: UUID, message: str
    ) -> Turn:
        """Save the failure, then at once reset the turn and submit it again, as a Retry would."""
        failed = await super().record_grading_failure(user_id, session_id, question_id, message)
        await self.reset_for_regrade(user_id, session_id, question_id)
        assert self.worker is not None
        self.worker.submit(AwaitingGrade(user_id, session_id, question_id))
        return failed


class BrokenFirstWriteStore(InMemorySessionStore):
    """A store whose first attempt to save a grade fails, the way a broken database would."""

    def __init__(self) -> None:
        """Start with one write failure waiting to happen."""
        super().__init__()
        self.failures_left = 1

    async def record_evaluation(
        self, user_id: UUID, session_id: UUID, question_id: UUID, evaluation: Evaluation
    ) -> Turn:
        """Fail once with an error that carries private text, then behave normally."""
        if self.failures_left > 0:
            self.failures_left -= 1
            raise RuntimeError(PRIVATE)
        return await super().record_evaluation(user_id, session_id, question_id, evaluation)


async def answered_turn(store: InMemorySessionStore, user_id: UUID | None = None) -> AwaitingGrade:
    """Create a preparation, a session and a question, answer it, and return its grading job."""
    if user_id is None:
        user_id = (await store.create_user(f"hash-{uuid4()}")).id
    preparation = await store.create_preparation(
        user_id, PreparationCreate(job_title=JOB_TITLE, job_description=JOB_DESCRIPTION)
    )
    session = await store.create_session(user_id, preparation.id)
    question = Question(text=QUESTION_TEXT, skill_id="react-rendering", difficulty=2)
    await store.add_question(user_id, session.id, question)
    await store.record_answer(
        user_id, session.id, question.id, Answer(transcript=TRANSCRIPT, duration=12.0)
    )
    return AwaitingGrade(user_id=user_id, session_id=session.id, question_id=question.id)


async def turn_of(store: InMemorySessionStore, job: AwaitingGrade) -> Turn:
    """Read the turn a job is about, straight from the store."""
    session = await store.get_session(job.user_id, job.session_id)
    assert session is not None
    return next(turn for turn in session.turns if turn.question.id == job.question_id)


def build_worker(
    store: InMemorySessionStore,
    llm: FakeLLM | GatedLLM,
    *,
    workers: int = 1,
    timeout_seconds: float = 30,
) -> GradingWorker:
    """A worker with test-friendly settings. It is not started yet."""
    return GradingWorker(store, llm, workers=workers, timeout_seconds=timeout_seconds)


@asynccontextmanager
async def running(worker: GradingWorker) -> AsyncGenerator[GradingWorker]:
    """Start the worker for the length of a block and always stop it afterwards."""
    await worker.start()
    try:
        yield worker
    finally:
        await asyncio.wait_for(worker.stop(), timeout=5)


async def settle(worker: GradingWorker) -> None:
    """Wait until the worker has nothing queued or running; fail after 5 s rather than hang."""
    await asyncio.wait_for(worker.join(), timeout=5)


async def let_other_tasks_run() -> None:
    """Give every waiting task a chance to move, without waiting for real time to pass."""
    for _ in range(20):
        await asyncio.sleep(0)


# Grading a turn


@pytest.mark.anyio
async def test_a_submitted_turn_is_graded_and_its_evaluation_is_stored(
    store: InMemorySessionStore,
):
    """After a turn is submitted, it ends up graded with the evaluation for its own question."""
    llm = FakeLLM(grade_reply())

    async with running(build_worker(store, llm)) as worker:
        job = await answered_turn(store)
        worker.submit(job)
        await settle(worker)

    turn = await turn_of(store, job)
    assert turn.status == TurnStatus.GRADED
    assert turn.evaluation is not None
    assert turn.evaluation.question_id == job.question_id
    assert len(llm.calls) == 1


@pytest.mark.anyio
async def test_the_model_gets_the_job_title_and_never_the_job_description(
    store: InMemorySessionStore,
):
    """Grading sends the job title as context, and the job description stays out of the prompt."""
    llm = FakeLLM(grade_reply())

    async with running(build_worker(store, llm)) as worker:
        job = await answered_turn(store)
        worker.submit(job)
        await settle(worker)

    prompt = "\n".join(message.content for message in llm.calls[0].messages)
    assert JOB_TITLE in prompt
    assert TRANSCRIPT in prompt
    assert JOB_DESCRIPTION not in prompt


# When grading fails


@pytest.mark.anyio
async def test_a_failed_grade_is_stored_with_the_agreed_sentence(store: InMemorySessionStore):
    """A model failure moves the turn to grading_failed with the fixed sentence for that failure."""
    llm = FakeLLM(LLMTimeoutError(PRIVATE))

    async with running(build_worker(store, llm)) as worker:
        job = await answered_turn(store)
        worker.submit(job)
        await settle(worker)

    turn = await turn_of(store, job)
    assert turn.status == TurnStatus.GRADING_FAILED
    assert turn.grading_error == GRADING_ERROR_MESSAGES[LLMTimeoutError]


@pytest.mark.anyio
async def test_the_stored_error_holds_neither_the_error_text_nor_the_answer(
    store: InMemorySessionStore,
):
    """What is saved on the failed turn is only the fixed sentence, whatever the error said."""
    llm = FakeLLM(LLMServerError(f"{PRIVATE} {TRANSCRIPT}"))

    async with running(build_worker(store, llm)) as worker:
        job = await answered_turn(store)
        worker.submit(job)
        await settle(worker)

    turn = await turn_of(store, job)
    assert turn.grading_error is not None
    assert PRIVATE not in turn.grading_error
    assert TRANSCRIPT not in turn.grading_error


@pytest.mark.anyio
async def test_an_unexpected_error_fails_that_turn_and_the_worker_goes_on(
    store: InMemorySessionStore,
):
    """A bug in one job fails only that turn with the generic sentence; the next job still runs."""
    llm = FakeLLM(RuntimeError(PRIVATE), grade_reply())

    async with running(build_worker(store, llm)) as worker:
        first = await answered_turn(store)
        second = await answered_turn(store)
        worker.submit(first)
        worker.submit(second)
        await settle(worker)

    assert (await turn_of(store, first)).grading_error == UNEXPECTED_GRADING_ERROR
    assert (await turn_of(store, second)).status == TurnStatus.GRADED


@pytest.mark.anyio
async def test_a_job_past_its_deadline_fails_as_too_slow_and_the_model_call_is_stopped(
    store: InMemorySessionStore,
):
    """When the deadline passes, the call is cancelled and the turn says it took too long."""
    llm = GatedLLM()  # the gate never opens, so the call can only end by the deadline

    async with running(build_worker(store, llm, timeout_seconds=0.05)) as worker:
        job = await answered_turn(store)
        worker.submit(job)
        await settle(worker)

    turn = await turn_of(store, job)
    assert turn.status == TurnStatus.GRADING_FAILED
    assert turn.grading_error == GRADING_ERROR_MESSAGES[TimeoutError]
    assert llm.interrupted == 1


@pytest.mark.anyio
async def test_a_failure_to_save_the_grade_is_logged_and_the_worker_goes_on(
    caplog: pytest.LogCaptureFixture,
):
    """If a grade cannot be saved, the turn keeps waiting, the cause is logged, the worker lives."""
    caplog.set_level(logging.INFO, logger="api.grading")
    store = BrokenFirstWriteStore()
    llm = FakeLLM(grade_reply(), grade_reply())

    async with running(build_worker(store, llm)) as worker:
        unsaved = await answered_turn(store)
        saved = await answered_turn(store)
        worker.submit(unsaved)
        worker.submit(saved)
        await settle(worker)

    assert (await turn_of(store, unsaved)).status == TurnStatus.AWAITING_GRADE
    assert (await turn_of(store, saved)).status == TurnStatus.GRADED
    assert "outcome=crashed reason=RuntimeError" in caplog.text
    assert PRIVATE not in caplog.text


# Work that needs no grading


@pytest.mark.anyio
async def test_a_graded_turn_is_not_graded_again(store: InMemorySessionStore):
    """Submitting a turn that already has its grade changes nothing and costs no model call."""
    llm = FakeLLM(grade_reply())

    async with running(build_worker(store, llm)) as worker:
        job = await answered_turn(store)
        worker.submit(job)
        await settle(worker)
        graded = await turn_of(store, job)
        worker.submit(job)
        await settle(worker)

    assert len(llm.calls) == 1
    assert await turn_of(store, job) == graded


@pytest.mark.anyio
async def test_a_failed_turn_is_not_retried_unless_it_is_reset(store: InMemorySessionStore):
    """A grading_failed turn waits for an explicit regrade; submitting it again does nothing."""
    llm = FakeLLM(LLMTimeoutError(PRIVATE))

    async with running(build_worker(store, llm)) as worker:
        job = await answered_turn(store)
        worker.submit(job)
        await settle(worker)
        worker.submit(job)
        await settle(worker)

    assert len(llm.calls) == 1
    assert (await turn_of(store, job)).status == TurnStatus.GRADING_FAILED


@pytest.mark.anyio
async def test_a_turn_deleted_before_its_job_runs_is_skipped_and_the_worker_goes_on(
    store: InMemorySessionStore,
):
    """If the person's data is deleted while a job waits, the job is dropped with no model call."""
    llm = FakeLLM(grade_reply())

    async with running(build_worker(store, llm)) as worker:
        deleted = await answered_turn(store)
        kept = await answered_turn(store)
        await store.delete_user(deleted.user_id)
        worker.submit(deleted)
        worker.submit(kept)
        await settle(worker)

    assert len(llm.calls) == 1
    assert (await turn_of(store, kept)).status == TurnStatus.GRADED


@pytest.mark.anyio
@pytest.mark.parametrize(
    "outcome", [grade_reply(), LLMTimeoutError(PRIVATE)], ids=["grade", "failure"]
)
async def test_data_deleted_while_a_turn_is_being_graded_is_skipped_not_an_error(
    store: InMemorySessionStore, caplog: pytest.LogCaptureFixture, outcome: Completion | Exception
):
    """If the person deletes their data mid-grading, saving the result is dropped quietly."""
    caplog.set_level(logging.INFO, logger="api.grading")
    llm = GatedLLM(outcome)

    async with running(build_worker(store, llm)) as worker:
        job = await answered_turn(store)
        worker.submit(job)
        await llm.wait_until_inside(1)
        await store.delete_user(job.user_id)
        llm.gate.set()
        await settle(worker)

    assert "outcome=skipped reason=nothing_to_grade" in caplog.text
    assert "crashed" not in caplog.text


@pytest.mark.anyio
@pytest.mark.parametrize(
    "outcome", [grade_reply(), LLMTimeoutError(PRIVATE)], ids=["grade", "failure"]
)
async def test_a_turn_settled_by_someone_else_mid_grading_is_skipped_not_an_error(
    store: InMemorySessionStore, caplog: pytest.LogCaptureFixture, outcome: Completion | Exception
):
    """If another run settles the turn during grading, this result is dropped and the other kept."""
    caplog.set_level(logging.INFO, logger="api.grading")
    llm = GatedLLM(outcome)

    async with running(build_worker(store, llm)) as worker:
        job = await answered_turn(store)
        worker.submit(job)
        await llm.wait_until_inside(1)
        await store.record_grading_failure(
            job.user_id, job.session_id, job.question_id, "Settled elsewhere."
        )
        llm.gate.set()
        await settle(worker)

    assert "outcome=skipped reason=nothing_to_grade" in caplog.text
    assert "crashed" not in caplog.text
    assert (await turn_of(store, job)).grading_error == "Settled elsewhere."


# One job per turn, and no lost work


@pytest.mark.anyio
async def test_submitting_a_turn_that_is_already_running_does_not_grade_it_twice(
    store: InMemorySessionStore,
):
    """A repeated submit while the turn is being graded does not start a second grading."""
    llm = GatedLLM()

    async with running(build_worker(store, llm, workers=2)) as worker:
        job = await answered_turn(store)
        worker.submit(job)
        await llm.wait_until_inside(1)
        worker.submit(job)
        await let_other_tasks_run()
        llm.gate.set()
        await settle(worker)

    assert llm.calls == 1
    assert (await turn_of(store, job)).status == TurnStatus.GRADED


@pytest.mark.anyio
async def test_a_retry_that_arrives_while_the_failure_is_being_saved_is_not_lost():
    """A regrade submitted at the very moment the old failure is saved still gets graded."""
    store = RetryWhileSavingFailureStore()
    llm = FakeLLM(LLMTimeoutError(PRIVATE), grade_reply())
    worker = build_worker(store, llm)
    store.worker = worker

    async with running(worker):
        job = await answered_turn(store)
        worker.submit(job)
        await settle(worker)

    assert (await turn_of(store, job)).status == TurnStatus.GRADED
    assert len(llm.calls) == 2


@pytest.mark.anyio
async def test_one_worker_grades_one_turn_at_a_time(store: InMemorySessionStore):
    """With a pool of one, the second turn waits in the queue until the first is done."""
    llm = GatedLLM()

    async with running(build_worker(store, llm, workers=1)) as worker:
        first = await answered_turn(store)
        second = await answered_turn(store)
        worker.submit(first)
        worker.submit(second)
        await llm.wait_until_inside(1)
        await let_other_tasks_run()
        assert llm.inside == 1
        llm.gate.set()
        await settle(worker)

    assert llm.calls == 2
    assert llm.most_inside == 1


@pytest.mark.anyio
async def test_two_workers_grade_two_turns_at_the_same_time(store: InMemorySessionStore):
    """With a pool of two, two different turns are graded at once."""
    llm = GatedLLM()

    async with running(build_worker(store, llm, workers=2)) as worker:
        first = await answered_turn(store)
        second = await answered_turn(store)
        worker.submit(first)
        worker.submit(second)
        await llm.wait_until_inside(2)
        llm.gate.set()
        await settle(worker)

    assert llm.most_inside == 2


def test_a_pool_with_no_workers_is_rejected(store: InMemorySessionStore):
    """A pool of zero workers would accept jobs and never grade them, so it cannot be built."""
    with pytest.raises(ValueError, match="at least one worker"):
        build_worker(store, FakeLLM(), workers=0)


# Starting and stopping


@pytest.mark.anyio
async def test_starting_grades_every_turn_an_earlier_run_left_waiting(
    store: InMemorySessionStore,
):
    """At startup, turns still awaiting a grade, from any user, are queued and graded."""
    mine = await answered_turn(store)
    someone_elses = await answered_turn(store)
    llm = FakeLLM(grade_reply(), grade_reply())

    async with running(build_worker(store, llm)) as worker:
        await settle(worker)

    assert (await turn_of(store, mine)).status == TurnStatus.GRADED
    assert (await turn_of(store, someone_elses)).status == TurnStatus.GRADED


@pytest.mark.anyio
async def test_stopping_leaves_unfinished_turns_waiting_and_the_next_start_grades_them(
    store: InMemorySessionStore,
):
    """Shutdown records no failure; running and queued turns stay waiting for the next start."""
    running_job = await answered_turn(store)
    queued_job = await answered_turn(store)
    stuck = GatedLLM()
    worker = build_worker(store, stuck, workers=1)

    await worker.start()
    await stuck.wait_until_inside(1)
    await asyncio.wait_for(worker.stop(), timeout=5)

    assert stuck.interrupted == 1
    for job in (running_job, queued_job):
        assert (await turn_of(store, job)).status == TurnStatus.AWAITING_GRADE
    await asyncio.wait_for(worker.join(), timeout=1)  # a stopped worker holds no queued work

    llm = FakeLLM(grade_reply(), grade_reply())
    async with running(build_worker(store, llm)) as next_worker:
        await settle(next_worker)

    for job in (running_job, queued_job):
        assert (await turn_of(store, job)).status == TurnStatus.GRADED


# What the log may say


@pytest.mark.anyio
async def test_each_job_logs_one_line_with_outcome_and_usage_and_no_content(
    store: InMemorySessionStore, caplog: pytest.LogCaptureFixture
):
    """One log line per job gives outcome, time and token counts, and none of the user's text."""
    caplog.set_level(logging.DEBUG)

    async with running(build_worker(store, FakeLLM(grade_reply()))) as worker:
        job = await answered_turn(store)
        worker.submit(job)
        await settle(worker)

    lines = [record.getMessage() for record in caplog.records if record.name == "api.grading"]
    assert len(lines) == 1
    assert lines[0].startswith("grading outcome=graded reason=-")
    assert "model_calls=1" in lines[0]
    assert "prompt_tokens=120" in lines[0]
    assert "completion_tokens=45" in lines[0]
    for private in (TRANSCRIPT, QUESTION_TEXT, JOB_TITLE, JOB_DESCRIPTION, FEEDBACK):
        assert private not in caplog.text


@pytest.mark.anyio
async def test_a_failed_job_logs_the_error_class_and_not_its_text(
    store: InMemorySessionStore, caplog: pytest.LogCaptureFixture
):
    """The log names the kind of error that failed the grade, and never repeats its text."""
    caplog.set_level(logging.DEBUG)
    llm = FakeLLM(LLMServerError(f"{PRIVATE} {TRANSCRIPT}"))

    async with running(build_worker(store, llm)) as worker:
        job = await answered_turn(store)
        worker.submit(job)
        await settle(worker)

    assert "outcome=failed reason=LLMServerError" in caplog.text
    assert PRIVATE not in caplog.text
    assert TRANSCRIPT not in caplog.text
