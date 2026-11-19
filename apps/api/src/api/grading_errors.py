"""The sentences that explain a failed grading job to the person.

When grading a turn fails, the turn keeps a short `grading_error`, and the report shows it next
to a Retry button. Two rules shape this module:

1. The sentence says what kind of failure it was and nothing else. It is chosen by the class of
   the error and is never built from the error's own text, because that text can hold a piece of
   the answer, the prompt or a raw provider reply, and none of those may reach a stored field.
2. Every sentence fits what a `Turn` accepts: not blank, no padding, at most 500 characters.

The lookup is by exact class, like `LLM_ERROR_MAP` in `main.py`.
"""

from evaluator import EvaluationError
from llm_gateway import (
    ContextBudgetExceededError,
    LLMAuthError,
    LLMConnectionError,
    LLMRateLimitError,
    LLMRequestError,
    LLMResponseError,
    LLMServerError,
    LLMTimeoutError,
)

GRADING_ERROR_MESSAGES: dict[type[BaseException], str] = {
    # `TimeoutError` is what the grading deadline raises; `LLMTimeoutError` is the provider's.
    TimeoutError: "Grading took too long. Try again.",
    LLMTimeoutError: "Grading took too long. Try again.",
    LLMRateLimitError: "The model was busy. Try again in a minute.",
    LLMConnectionError: "The model could not be reached. Try again.",
    LLMServerError: "The model could not be reached. Try again.",
    EvaluationError: "The model's grade could not be read. Try again.",
    LLMResponseError: "The model's grade could not be read. Try again.",
    ContextBudgetExceededError: "The answer is too long for the model to grade.",
    LLMAuthError: "Grading is not set up correctly on this server.",
    LLMRequestError: "Grading is not set up correctly on this server.",
}
"""Fixed sentence for each failure the grader expects, keyed by the exact error class."""

UNEXPECTED_GRADING_ERROR = "Grading failed unexpectedly. Try again."
"""Sentence for any failure that has no entry of its own in `GRADING_ERROR_MESSAGES`."""


def describe_grading_failure(error: BaseException) -> str:
    """Return the safe sentence for a grading failure, chosen by the class of the error.

    The text of `error` is never read, so nothing private can leak through it.
    """
    return GRADING_ERROR_MESSAGES.get(type(error), UNEXPECTED_GRADING_ERROR)
