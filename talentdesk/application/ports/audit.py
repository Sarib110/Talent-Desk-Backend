from typing import Any, Dict, List, Optional, Protocol, runtime_checkable

from talentdesk.application.ports.port import Port


@runtime_checkable
class AuditLog(Protocol):
    async def record(self, entry: Dict[str, Any]) -> None: ...

    async def history(
        self,
        *,
        entity_type: Optional[str] = None,
        entity_id: Optional[str] = None,
        parent_id: Optional[str] = None,
        actor: Optional[str] = None,
        before_id: Optional[int] = None,
        limit: int = 100,
    ) -> List[Dict[str, Any]]: ...


audit_log = Port("audit log")
