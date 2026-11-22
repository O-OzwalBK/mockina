"""Background grading: turn each submitted answer into a stored grade, away from the request.

A route that receives an answer must answer at once, but grading takes seconds. So the route
stores the answer, hands a small job (three ids) to a `GradingWorker`, and returns. The worker
reads the turn from the store, asks the evaluator to grade it, and writes the result back:

    route --submit(job)--> queue --> worker --> evaluator --> store (graded or grading_failed)

Rules the worker keeps:

- One job per turn at a time. A turn that is submitted again while it is queued or running is
  remembered and checked once more afterwards, so a Retry pressed at the wrong moment is never
  lost, and a repeated request never grades the same turn twice.
- Nothing is lost on shutdown. A job that is stopped records nothing, so its turn stays
  `awaiting_grade`, and the next start queues every such turn again.
- A turn that has already been graded, or whose data was deleted, is a normal outcome, not an
  error.
- Nothing private is stored or logged. A failed turn keeps a fixed sentence chosen by the kind
  of error, and each job logs one line with its outcome and usage numbers.

The queue lives in the memory of one process, so run the API with `--workers 1`.
"""

import asyncio
import logging
from dataclasses import dataclass
from time import perf_counter
from typing import Protocol

from contracts import Answer, Evaluation, Question, TurnStatus
from evaluator import grade_answer
from llm_gateway import LLM
from session_store import AwaitingGrade, InvalidStateError, NotFoundError, SessionStore

from api.grading_errors import describe_grading_failure
from api.model_calls import MeteredLLM

logger = logging.getLogger(__name__)

NOTHING_TO_GRADE = "nothing_to_grade"
"""Log reason for a job whose turn was already handled or no longer exists."""


class Grader(Protocol):
    """Anything that accepts a turn to be graded in the background."""

    def submit(self, job: AwaitingGrade) -> None:
        """Queue the turn for grading and return at once. Safe to call again for the same turn."""
        ...


@dataclass(frozen=True)
class _Work:
    """What the evaluator needs to grade one turn, read fresh from the store."""

    question: Question
    answer: Answer
    job_title: str


class GradingWorker:
    """A small pool of background tasks that grade answers one job at a time each."""

    def __init__(
        self, store: SessionStore, llm: LLM, *, workers: int, timeout_seconds: float
    ) -> None:
        """Prepare a pool of `workers` tasks; nothing runs until `start` is called.

        `timeout_seconds` is the longest one grading job may take, counting every model call
        it makes. The settings choose both numbers, so they have no default here.
        """
        if workers < 1:
            raise ValueError("A grading pool needs at least one worker.")
        self._store = store
        self._llm = llm
        self._workers = workers
        self._timeout_seconds = timeout_seconds
        self._queue: asyncio.Queue[AwaitingGrade] = asyncio.Queue()
        # Every turn that is queued or running, and whether it must be checked once more
        # afterwards because it was submitted again in the meantime.
        self._active: dict[AwaitingGrade, bool] = {}
        self._tasks: list[asyncio.Task[None]] = []

    def submit(self, job: AwaitingGrade) -> None:
        """Queue a turn for grading and return at once.

        A turn that is already queued or running is not queued a second time. It is marked to
        be checked once more when its current job ends: the second check reads the turn first,
        so it does nothing if the turn was graded, and grades it if it was reset meanwhile.
        """
        if job in self._active:
            self._active[job] = True
            return
        self._active[job] = False
        self._queue.put_nowait(job)

    async def start(self) -> None:
        """Queue every turn still awaiting a grade, then start the worker tasks."""
        for waiting in await self._store.list_awaiting_grade():
            self.submit(waiting)
        self._tasks = [
            asyncio.create_task(self._work_loop(), name=f"grading-worker-{number}")
            for number in range(1, self._workers + 1)
        ]

    async def stop(self) -> None:
        """Stop the workers and drop the queue; unfinished turns stay awaiting a grade.

        A job that is running is cancelled, and a cancelled job records nothing. The turns
        stay `awaiting_grade` in the store, so the next `start` queues them again.
        """
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []
        while not self._queue.empty():
            self._queue.get_nowait()
            self._queue.task_done()
        self._active.clear()

    async def join(self) -> None:
        """Wait until nothing is queued or running. Tests use it to know grading has settled."""
        await self._queue.join()

    async def _work_loop(self) -> None:
        """Take one job at a time from the queue, forever, until the task is cancelled."""
        while True:
            job = await self._queue.get()
            try:
                await self._process(job)
            finally:
                self._finish(job)

    def _finish(self, job: AwaitingGrade) -> None:
        """Forget a finished job, or queue it again if it was submitted while it ran."""
        run_again = self._active.pop(job, False)
        if run_again:
            self._active[job] = False
            self._queue.put_nowait(job)
        self._queue.task_done()

    async def _process(self, job: AwaitingGrade) -> None:
        """Run one job and log one line about it. Only a cancellation ever escapes."""
        started = perf_counter()
        meter = MeteredLLM(self._llm)
        outcome, reason = "crashed", "-"
        try:
            outcome, reason = await self._grade(job, meter)
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        except Exception as error:
            # Last resort: the store can raise errors nobody planned for (a broken database).
            # The turn stays awaiting_grade, and only the error's class is logged, because its
            # text could hold anything.
            outcome, reason = "crashed", type(error).__name__
        finally:
            level = {"crashed": logging.ERROR, "failed": logging.WARNING}.get(outcome, logging.INFO)
            logger.log(
                level,
                "grading outcome=%s reason=%s duration_ms=%d model_calls=%d "
                "prompt_tokens=%s completion_tokens=%s",
                outcome,
                reason,
                int((perf_counter() - started) * 1000),
                meter.calls,
                meter.prompt_tokens,
                meter.completion_tokens,
            )

    async def _grade(self, job: AwaitingGrade, llm: LLM) -> tuple[str, str]:
        """Grade the turn and save the result. Returns the outcome and reason to log."""
        work = await self._load(job)
        if work is None:
            return "skipped", NOTHING_TO_GRADE

        try:
            async with asyncio.timeout(self._timeout_seconds):
                evaluation = await grade_answer(
                    llm,
                    question=work.question,
                    answer=work.answer,
                    job_title=work.job_title,
                )
        except Exception as error:
            # Any failure of the grading itself, expected or not, ends in grading_failed.
            # Otherwise the turn would wait forever and fail again after every restart.
            return await self._save_failure(job, error)
        return await self._save_grade(job, evaluation)

    async def _load(self, job: AwaitingGrade) -> _Work | None:
        """Read what grading needs, or None when there is nothing to grade any more."""
        session = await self._store.get_session(job.user_id, job.session_id)
        if session is None:
            return None
        turn = next((t for t in session.turns if t.question.id == job.question_id), None)
        # A turn awaiting a grade always has an answer; the last check also tells the type
        # checker so.
        if turn is None or turn.status != TurnStatus.AWAITING_GRADE or turn.answer is None:
            return None
        preparation = await self._store.get_preparation(job.user_id, session.preparation_id)
        if preparation is None:
            return None
        return _Work(turn.question, turn.answer, preparation.job_title)

    async def _save_grade(self, job: AwaitingGrade, evaluation: Evaluation) -> tuple[str, str]:
        """Store the evaluation. A turn that moved on or vanished meanwhile is not an error."""
        try:
            await self._store.record_evaluation(
                job.user_id, job.session_id, job.question_id, evaluation
            )
        except (InvalidStateError, NotFoundError):
            return "skipped", NOTHING_TO_GRADE
        return "graded", "-"

    async def _save_failure(self, job: AwaitingGrade, error: Exception) -> tuple[str, str]:
        """Store the fixed sentence for this failure on the turn, never the error's own text."""
        try:
            await self._store.record_grading_failure(
                job.user_id, job.session_id, job.question_id, describe_grading_failure(error)
            )
        except (InvalidStateError, NotFoundError):
            return "skipped", NOTHING_TO_GRADE
        return "failed", type(error).__name__
