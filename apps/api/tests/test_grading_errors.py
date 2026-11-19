"""Tests for the sentences that explain a failed grading job to the person."""

import pytest
from api.grading_errors import (
    GRADING_ERROR_MESSAGES,
    UNEXPECTED_GRADING_ERROR,
    describe_grading_failure,
)
from contracts.turn import MAX_GRADING_ERROR_LENGTH
from evaluator import EvaluationError
from llm_gateway import (
    ContextBudgetExceededError,
    LLMAuthError,
    LLMConnectionError,
    LLMError,
    LLMRateLimitError,
    LLMRequestError,
    LLMResponseError,
    LLMServerError,
    LLMTimeoutError,
)

# Pretend the error text carries something private, to prove it never reaches the sentence.
PRIVATE = "the candidate said their salary is 90000"

# Every failure kind with the sentence agreed for it. This list is the specification.
KNOWN_FAILURES: list[tuple[BaseException, str]] = [
    (TimeoutError(PRIVATE), "Grading took too long. Try again."),
    (LLMTimeoutError(PRIVATE), "Grading took too long. Try again."),
    (LLMRateLimitError(PRIVATE, retry_after=30), "The model was busy. Try again in a minute."),
    (LLMConnectionError(PRIVATE), "The model could not be reached. Try again."),
    (LLMServerError(PRIVATE), "The model could not be reached. Try again."),
    (
        EvaluationError(PRIVATE, failures=("invalid_json",), attempts=2),
        "The model's grade could not be read. Try again.",
    ),
    (LLMResponseError(PRIVATE), "The model's grade could not be read. Try again."),
    (
        ContextBudgetExceededError(PRIVATE, estimated_tokens=9000, budget_tokens=8000),
        "The answer is too long for the model to grade.",
    ),
    (LLMAuthError(PRIVATE), "Grading is not set up correctly on this server."),
    (LLMRequestError(PRIVATE), "Grading is not set up correctly on this server."),
]
KNOWN_IDS = [type(error).__name__ for error, _ in KNOWN_FAILURES]

# Failures nobody planned for. LLMError itself is the gateway's base class, never raised as is.
UNPLANNED_FAILURES: list[BaseException] = [
    RuntimeError(PRIVATE),
    ValueError(PRIVATE),
    KeyError(PRIVATE),
    LLMError(PRIVATE),
]
UNPLANNED_IDS = [type(error).__name__ for error in UNPLANNED_FAILURES]


# What each kind of failure is called


@pytest.mark.parametrize(("error", "sentence"), KNOWN_FAILURES, ids=KNOWN_IDS)
def test_each_known_failure_gets_the_sentence_agreed_for_it(error: BaseException, sentence: str):
    """A failure the grader expects is explained with the sentence chosen for that kind."""
    assert describe_grading_failure(error) == sentence


@pytest.mark.parametrize("error", UNPLANNED_FAILURES, ids=UNPLANNED_IDS)
def test_an_unplanned_failure_gets_the_generic_sentence(error: BaseException):
    """Any failure with no entry of its own falls back to the generic sentence."""
    assert describe_grading_failure(error) == UNEXPECTED_GRADING_ERROR


def test_the_table_lists_exactly_the_failure_kinds_in_this_file():
    """Adding or removing a kind of failure is a decision that must change this file too."""
    assert set(GRADING_ERROR_MESSAGES) == {type(error) for error, _ in KNOWN_FAILURES}


# What the sentence must never contain


@pytest.mark.parametrize(
    "error",
    [error for error, _ in KNOWN_FAILURES] + UNPLANNED_FAILURES,
    ids=KNOWN_IDS + UNPLANNED_IDS,
)
def test_the_sentence_never_repeats_the_text_of_the_error(error: BaseException):
    """The error text can hold an answer or a provider reply, so it never reaches the person."""
    assert PRIVATE not in describe_grading_failure(error)


# What the turn will accept


def test_there_is_a_sentence_to_check():
    """The checks below loop over the table, so an empty table must not pass them silently."""
    assert len(GRADING_ERROR_MESSAGES) > 0


@pytest.mark.parametrize("sentence", [*GRADING_ERROR_MESSAGES.values(), UNEXPECTED_GRADING_ERROR])
def test_every_sentence_fits_what_a_turn_stores(sentence: str):
    """A turn rejects an empty or padded grading error, or one over its length limit."""
    assert sentence == sentence.strip()
    assert 1 <= len(sentence) <= MAX_GRADING_ERROR_LENGTH
