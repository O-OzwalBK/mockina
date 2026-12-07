"""Dependencies shared by API routers and replaceable in tests."""

from typing import Annotated, cast

from fastapi import Depends, Request
from llm_gateway import LLM
from session_store import SessionStore
from skill_graph import SkillCatalog, SkillStore

from api.grading import Grader
from api.interview_services import Interviewer
from api.locks import KeyedLocks
from api.settings import ApiSettings


def get_llm(request: Request) -> LLM:
    """Return the app-owned language model so tests can replace the dependency."""
    return cast(LLM, request.app.state.llm)


def get_skill_catalog(request: Request) -> SkillCatalog:
    """Return the app-owned skill catalog so tests can replace catalog storage."""
    store = cast(SkillStore, request.app.state.skill_store)
    return store.catalog


def get_store(request: Request) -> SessionStore:
    """Return the app-owned session store so tests can replace the dependency."""
    return cast(SessionStore, request.app.state.store)


def get_api_settings(request: Request) -> ApiSettings:
    """Return the settings the app was built with, so tests can replace the dependency."""
    return cast(ApiSettings, request.app.state.api_settings)


def get_interviewer(request: Request) -> Interviewer:
    """Return the app-owned question source so tests can replace it."""
    return cast(Interviewer, request.app.state.interviewer)


def get_grader(request: Request) -> Grader:
    """Return the app-owned grading queue so tests can replace it."""
    return cast(Grader, request.app.state.grader)


def get_session_locks(request: Request) -> KeyedLocks:
    """Return the per-session locks that keep two requests from asking the model twice."""
    return cast(KeyedLocks, request.app.state.session_locks)


StoreDep = Annotated[SessionStore, Depends(get_store)]
"""Route parameter type: the app's session store."""

SettingsDep = Annotated[ApiSettings, Depends(get_api_settings)]
"""Route parameter type: the settings the app was built with."""

InterviewerDep = Annotated[Interviewer, Depends(get_interviewer)]
"""Route parameter type: the app's question source."""

GraderDep = Annotated[Grader, Depends(get_grader)]
"""Route parameter type: the app's background grading queue."""

SessionLocksDep = Annotated[KeyedLocks, Depends(get_session_locks)]
"""Route parameter type: the app's per-session locks."""
