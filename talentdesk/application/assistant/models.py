from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field


class FocusContext(BaseModel):
    title: Optional[str] = None
    text: Optional[str] = None
    kind: Optional[str] = None


class ChatContext(BaseModel):
    active_tab: Literal["home", "cv-extraction", "local-hiring", "onboarding"] = "home"
    batch_id: Optional[str] = None
    cv_id: Optional[str] = None
    job_id: Optional[str] = None
    applicant_id: Optional[str] = None
    candidate_id: Optional[str] = None
    focus: Optional[FocusContext] = None
    quote: Optional[str] = None
    language: Literal["en", "ar"] = "en"


class ChatRequest(BaseModel):
    message: str
    session_id: Optional[str] = None
    context: ChatContext = Field(default_factory=ChatContext)


class ChatResponse(BaseModel):
    reply: str
    intent: Literal["qa", "action"] = "qa"
    action_type: Optional[str] = None
    action_payload: Optional[Dict[str, Any]] = None
    suggestions: List[str] = Field(default_factory=list)
