from __future__ import annotations

import os

from talentdesk.domain.file_types import PREVIEWABLE_EXTENSIONS

OWNER_ID = "talentdesk"
LOCAL_UPLOAD_DIR = os.getenv("LOCAL_UPLOAD_DIR", "uploads")
DEFAULT_CHAT_MODEL = os.getenv("CHAT_MODEL", "gemini-2.5-flash")
DEFAULT_PRO_MODEL = os.getenv("PRO_MODEL", "gemini-2.5-pro")

SUPPORTED_EXTENSIONS = set(PREVIEWABLE_EXTENSIONS)
COMPANY_NAME = os.getenv("COMPANY_NAME", "")
COMPANY_NAME_AR = os.getenv("COMPANY_NAME_AR", "")
COMPANY_LOGO_PATH = os.getenv("COMPANY_LOGO_PATH", "")
