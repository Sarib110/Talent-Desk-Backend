from __future__ import annotations

import os

from talentdesk.domain.file_types import PREVIEWABLE_EXTENSIONS

OWNER_ID = "sarah_admin@diyarme.com"
LOCAL_UPLOAD_DIR = os.getenv("LOCAL_UPLOAD_DIR", "uploads")
DEFAULT_CHAT_MODEL = os.getenv("CV_RECRUITMENT_CHAT_MODEL", "gemini-2.5-flash")
DEFAULT_PRO_MODEL = os.getenv("CV_RECRUITMENT_PRO_MODEL", "gemini-2.5-pro")

SUPPORTED_EXTENSIONS = set(PREVIEWABLE_EXTENSIONS)
