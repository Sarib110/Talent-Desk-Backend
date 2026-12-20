from typing import Optional

from pydantic import BaseModel, Field


class AuthenticatedUser(BaseModel):
    model_config = {"arbitrary_types_allowed": True}

    user_id: str
    workspace_id: Optional[str] = None
    email: Optional[str] = None
    name: Optional[str] = None
    agent_code: Optional[str] = None
    is_super_user: bool = False
    employee_number: Optional[str] = None
    is_watermark_enabled: bool = True
    raw_token: str = Field(default="", exclude=True)
    token_verified: bool = Field(default=True, exclude=True)
