import re
import threading
import uuid
from datetime import datetime, timezone
from typing import Any, Optional, Protocol

from talentdesk.application.ports.port import Port

TITLE_CHARS = 80
PREVIEW_CHARS = 160


def short_title(text: str) -> str:
    title = re.sub(r"\s+", " ", text or "").strip()
    return title if len(title) <= TITLE_CHARS else title[: TITLE_CHARS - 1].rstrip() + "…"


class ChatStore(Protocol):
    def create_conversation(
        self, agent: str, record_id: str, user_id: str, workspace_id: Optional[str], title: str
    ) -> dict: ...

    def conversation(self, agent: str, record_id: str, user_id: str, conversation_id: str) -> Optional[dict]: ...

    def conversations(self, agent: str, record_id: str, user_id: str, limit: int = 100) -> list[dict]: ...

    def set_title(self, conversation_id: str, title: str) -> None: ...

    def delete_conversation(self, conversation_id: str) -> bool: ...

    def add_message(self, conversation_id: str, role: str, content: str, **fields: Any) -> dict: ...

    def messages(self, conversation_id: str, limit: int = 50) -> list[dict]: ...

    def add_proposal(self, **fields: Any) -> dict: ...

    def proposal(self, agent: str, record_id: str, proposal_id: str) -> Optional[dict]: ...

    def proposals(self, agent: str, record_id: str, ids: list[str]) -> list[dict]: ...

    def resolve_proposal(
        self, proposal_id: str, status: str, expected: str = "pending", changes: Optional[list[dict]] = None
    ) -> bool: ...

    def add_attachment(self, **fields: Any) -> dict: ...

    def attachments(self, agent: str, record_id: str, user_id: str, ids: list[str]) -> list[dict]: ...

    def add_version(self, **fields: Any) -> dict: ...

    def versions(
        self, agent: str, record_id: str, target_key: str, target_ref: Optional[str], limit: int = 50
    ) -> list[dict]: ...

    def version(self, agent: str, record_id: str, version_id: str) -> Optional[dict]: ...

    def originals(self, agent: str, record_id: str) -> list[dict]: ...


CONVERSATION_ROLES = ("user", "assistant")

_MESSAGE_FIELDS = ("target_key", "target_ref", "action", "version_id", "attachment_ids", "meta")
_PROPOSAL_FIELDS = ("id", "agent", "record_id", "conversation_id", "user_id", "message_id", "explanation", "changes")
_ATTACHMENT_FIELDS = (
    "agent",
    "record_id",
    "user_id",
    "workspace_id",
    "filename",
    "content_type",
    "size_bytes",
    "pages",
    "text",
    "storage_uri",
    "scan_status",
)
_VERSION_FIELDS = ("agent", "record_id", "target_key", "target_ref", "text", "source", "created_by", "message_id")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _summary(conversation: dict, messages: list[dict]) -> dict:
    first_question = next((m["content"] for m in messages if m["role"] == "user"), "")
    last_answer = next((m["content"] for m in reversed(messages) if m["role"] == "assistant"), "")
    return {
        "id": conversation["id"],
        "title": conversation.get("title") or short_title(first_question),
        "created_at": conversation["created_at"],
        "updated_at": conversation["updated_at"],
        "question_count": sum(1 for m in messages if m["role"] == "user"),
        "preview": (last_answer or "")[:PREVIEW_CHARS],
    }


class InMemoryChatStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._conversations: dict[str, dict] = {}
        self._messages: list[dict] = []
        self._proposals: dict[str, dict] = {}
        self._attachments: list[dict] = []
        self._versions: list[dict] = []

    def create_conversation(self, agent, record_id, user_id, workspace_id, title):
        now = _now()
        row = {
            "id": str(uuid.uuid4()),
            "agent": agent,
            "record_id": record_id,
            "user_id": user_id,
            "workspace_id": workspace_id,
            "title": title,
            "created_at": now,
            "updated_at": now,
        }
        with self._lock:
            self._conversations[row["id"]] = row
        return dict(row)

    def conversation(self, agent, record_id, user_id, conversation_id):
        with self._lock:
            row = self._conversations.get(conversation_id)
        if row and (row["agent"], row["record_id"], row["user_id"]) == (agent, record_id, user_id):
            return dict(row)
        return None

    def conversations(self, agent, record_id, user_id, limit=100):
        with self._lock:
            owned = [
                dict(c)
                for c in self._conversations.values()
                if (c["agent"], c["record_id"], c["user_id"]) == (agent, record_id, user_id)
            ]
            messages = {
                c["id"]: [
                    dict(m)
                    for m in self._messages
                    if m["conversation_id"] == c["id"] and m["role"] in CONVERSATION_ROLES
                ]
                for c in owned
            }
        listed = [_summary(c, messages[c["id"]]) for c in owned if messages[c["id"]]]
        return sorted(listed, key=lambda s: s["updated_at"], reverse=True)[:limit]

    def set_title(self, conversation_id, title):
        with self._lock:
            if conversation_id in self._conversations:
                self._conversations[conversation_id]["title"] = title

    def delete_conversation(self, conversation_id):
        with self._lock:
            if self._conversations.pop(conversation_id, None) is None:
                return False
            self._messages = [m for m in self._messages if m["conversation_id"] != conversation_id]
            self._proposals = {k: p for k, p in self._proposals.items() if p["conversation_id"] != conversation_id}
        return True

    def add_message(self, conversation_id, role, content, **fields):
        row = {
            "id": str(uuid.uuid4()),
            "conversation_id": conversation_id,
            "role": role,
            "content": content,
            **{key: fields.get(key) for key in _MESSAGE_FIELDS},
            "created_at": _now(),
        }
        row["attachment_ids"] = row["attachment_ids"] or []
        row["meta"] = row["meta"] or {}
        with self._lock:
            self._messages.append(row)
            if role in CONVERSATION_ROLES and conversation_id in self._conversations:
                self._conversations[conversation_id]["updated_at"] = row["created_at"]
        return dict(row)

    def messages(self, conversation_id, limit=50):
        with self._lock:
            rows = [dict(m) for m in self._messages if m["conversation_id"] == conversation_id]
        return rows[-limit:]

    def add_proposal(self, **fields):
        row = {
            **{key: fields.get(key) for key in _PROPOSAL_FIELDS},
            "status": "pending",
            "created_at": _now(),
            "resolved_at": None,
        }
        row["id"] = row["id"] or str(uuid.uuid4())
        with self._lock:
            self._proposals[row["id"]] = row
        return dict(row)

    def proposal(self, agent, record_id, proposal_id):
        with self._lock:
            row = self._proposals.get(proposal_id)
        if row and (row["agent"], row["record_id"]) == (agent, record_id):
            return dict(row)
        return None

    def proposals(self, agent, record_id, ids):
        return [p for p in (self.proposal(agent, record_id, pid) for pid in ids) if p]

    def resolve_proposal(self, proposal_id, status, expected="pending", changes=None):
        with self._lock:
            row = self._proposals.get(proposal_id)
            if not row or row["status"] != expected:
                return False
            row["status"], row["resolved_at"] = status, _now()
            if changes is not None:
                row["changes"] = changes
        return True

    def add_attachment(self, **fields):
        row = {"id": str(uuid.uuid4()), **{key: fields.get(key) for key in _ATTACHMENT_FIELDS}, "created_at": _now()}
        with self._lock:
            self._attachments.append(row)
        return dict(row)

    def attachments(self, agent, record_id, user_id, ids):
        wanted = set(ids)
        with self._lock:
            return [
                dict(a)
                for a in self._attachments
                if a["id"] in wanted and (a["agent"], a["record_id"], a["user_id"]) == (agent, record_id, user_id)
            ]

    def add_version(self, **fields):
        row = {"id": str(uuid.uuid4()), **{key: fields.get(key) for key in _VERSION_FIELDS}, "created_at": _now()}
        with self._lock:
            self._versions.append(row)
        return dict(row)

    def versions(self, agent, record_id, target_key, target_ref, limit=50):
        with self._lock:
            rows = [
                dict(v)
                for v in self._versions
                if (v["agent"], v["record_id"], v["target_key"], v["target_ref"] or "")
                == (agent, record_id, target_key, target_ref or "")
            ]
        return list(reversed(rows))[:limit]

    def version(self, agent, record_id, version_id):
        with self._lock:
            return next(
                (
                    dict(v)
                    for v in self._versions
                    if v["id"] == version_id and (v["agent"], v["record_id"]) == (agent, record_id)
                ),
                None,
            )

    def originals(self, agent, record_id):
        first: dict = {}
        with self._lock:
            for v in self._versions:
                if (v["agent"], v["record_id"], v["source"]) == (agent, record_id, "original"):
                    first.setdefault((v["target_key"], v["target_ref"] or ""), dict(v))
        return list(first.values())


conversations = Port("chat store")
