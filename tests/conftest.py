import os

os.environ.setdefault("JWT_SECRET_KEY", "test-secret")

from talentdesk.application.ports.audit import audit_log  # noqa: E402
from talentdesk.bootstrap import wire  # noqa: E402
from tests.fakes import MemoryAuditLog  # noqa: E402

wire()
audit_log.bind(MemoryAuditLog())
