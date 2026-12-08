"""Routes for answering a question and for trying a failed grade again.

Both routes only change the turn in the store and hand a small job to the grader. Grading itself
happens later, in the background (see `api.grading`), so these routes answer at once.
"""

from uuid import UUID

from contracts import Answer, Turn, TurnStatus
from fastapi import APIRouter, status
from session_store import AwaitingGrade

from api.auth import CurrentUser
from api.dependencies import GraderDep, StoreDep
from api.errors import error_responses
from api.product_models import AnswerReceipt

router = APIRouter(tags=["turns"])


@router.put(
    "/v1/sessions/{session_id}/turns/{question_id}/answer",
    summary="Submit Answer",
    response_description="A receipt: the answer is stored and waiting to be graded.",
    response_model=AnswerReceipt,
    responses=error_responses(401, 404, 409, 422),
)
async def submit_answer(
    session_id: UUID,
    question_id: UUID,
    answer: Answer,
    user: CurrentUser,
    store: StoreDep,
    grader: GraderDep,
) -> AnswerReceipt:
    """Store the answer to a question and queue it for grading, without waiting for the grade.

    Safe to repeat. Sending the same answer again answers 200 with a receipt for the turn as it
    is now. While the turn still awaits its grade it is queued again, which is harmless; once it
    is graded or has failed it is left alone (use regrade to retry a failure). Poll
    `GET /v1/sessions/{session_id}/status` to see when the grade is ready, then read the
    session for it.

    Errors: 404 `not_found` when the session or question does not exist or is not yours; 409
    `invalid_state` when the question already has a different answer, or when the session is
    not in progress and the question has no answer yet.
    """
    turn = await store.record_answer(user.id, session_id, question_id, answer)
    if turn.status == TurnStatus.AWAITING_GRADE:
        grader.submit(AwaitingGrade(user.id, session_id, question_id))
    return AnswerReceipt(question_id=turn.question.id, status=turn.status)


@router.post(
    "/v1/sessions/{session_id}/turns/{question_id}/regrade",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Regrade Answer",
    response_description="The turn, back to awaiting its grade and queued again.",
    response_model=Turn,
    responses=error_responses(401, 404, 409, 422),
)
async def regrade_answer(
    session_id: UUID,
    question_id: UUID,
    user: CurrentUser,
    store: StoreDep,
    grader: GraderDep,
) -> Turn:
    """Try grading again an answer whose grading failed.

    The turn goes back to `awaiting_grade`, its `grading_error` is cleared, and the answer is
    queued again; the reply is 202 because the grade is not ready yet. Poll
    `GET /v1/sessions/{session_id}/status` to see when it is.

    Errors: 404 `not_found` when the session or question does not exist or is not yours; 409
    `invalid_state` when the turn has not failed, which also covers pressing Retry twice.
    """
    turn = await store.reset_for_regrade(user.id, session_id, question_id)
    grader.submit(AwaitingGrade(user.id, session_id, question_id))
    return turn
