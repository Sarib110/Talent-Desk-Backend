from __future__ import annotations

import json
import uuid
from datetime import datetime
from typing import Optional

from talentdesk.application.ports.chat_store import (
    _ATTACHMENT_FIELDS,
    _PROPOSAL_FIELDS,
    _VERSION_FIELDS,
    CONVERSATION_ROLES,
    PREVIEW_CHARS,
    short_title,
)

SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS chat_conversations (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        agent text NOT NULL,
        record_id text NOT NULL,
        user_id text NOT NULL,
        workspace_id text,
        title text NOT NULL DEFAULT '',
        created_at timestamptz NOT NULL DEFAULT now(),
        updated_at timestamptz NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS conversations_owner_idx ON chat_conversations (agent, record_id, user_id, updated_at DESC)",
    """
    CREATE TABLE IF NOT EXISTS chat_messages (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        seq bigserial,
        conversation_id uuid NOT NULL REFERENCES chat_conversations(id) ON DELETE CASCADE,
        role text NOT NULL,
        content text NOT NULL DEFAULT '',
        target_key text,
        target_ref text,
        selection jsonb,
        action text,
        version_id uuid,
        attachment_ids jsonb NOT NULL DEFAULT '[]'::jsonb,
        meta jsonb NOT NULL DEFAULT '{}'::jsonb,
        created_at timestamptz NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS messages_conversation_seq_idx ON chat_messages (conversation_id, seq)",
    """
    CREATE TABLE IF NOT EXISTS chat_attachments (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        agent text NOT NULL,
        record_id text NOT NULL,
        user_id text NOT NULL,
        workspace_id text,
        filename text NOT NULL,
        content_type text,
        size_bytes integer,
        pages integer,
        text text NOT NULL DEFAULT '',
        storage_uri text,
        scan_status text,
        created_at timestamptz NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS attachments_record_idx ON chat_attachments (agent, record_id, user_id)",
    """
    CREATE TABLE IF NOT EXISTS chat_versions (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        seq bigserial,
        agent text NOT NULL,
        record_id text NOT NULL,
        target_key text NOT NULL,
        target_ref text,
        text text NOT NULL,
        source text NOT NULL,
        created_by text,
        message_id uuid,
        created_at timestamptz NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS versions_target_seq_idx ON chat_versions (agent, record_id, target_key, target_ref, seq)",
    """
    CREATE TABLE IF NOT EXISTS chat_proposals (
        id uuid PRIMARY KEY,
        agent text NOT NULL,
        record_id text NOT NULL,
        conversation_id uuid NOT NULL REFERENCES chat_conversations(id) ON DELETE CASCADE,
        user_id text NOT NULL,
        message_id uuid,
        explanation text NOT NULL DEFAULT '',
        changes jsonb NOT NULL DEFAULT '[]'::jsonb,
        status text NOT NULL DEFAULT 'pending',
        created_at timestamptz NOT NULL DEFAULT now(),
        resolved_at timestamptz
    )
    """,
    "CREATE INDEX IF NOT EXISTS proposals_record_idx ON chat_proposals (agent, record_id)",
)


async def ensure_schema(cur) -> None:
    for statement in SCHEMA_STATEMENTS:
        await cur.execute(statement)


def _plain(row: Optional[dict]) -> Optional[dict]:
    if row is None:
        return None
    out = {}
    for key, value in row.items():
        if key == "seq":
            continue
        if isinstance(value, uuid.UUID):
            value = str(value)
        elif isinstance(value, datetime):
            value = value.isoformat()
        out[key] = value
    return out


class PostgresChatStore:
    def _rows(self, sql: str, params: tuple) -> list[dict]:
        from psycopg.rows import dict_row

        from talentdesk.adapters.outbound.postgres.connection import get_base_connection

        with get_base_connection() as conn:
            conn.row_factory = dict_row
            rows = conn.execute(sql, params).fetchall()
        return [_plain(row) for row in rows]

    def _row(self, sql: str, params: tuple) -> Optional[dict]:
        rows = self._rows(sql, params)
        return rows[0] if rows else None

    def create_conversation(self, agent, record_id, user_id, workspace_id, title):
        return self._row(
            """
            INSERT INTO chat_conversations (agent, record_id, user_id, workspace_id, title)
            VALUES (%s, %s, %s, %s, %s)
            RETURNING *
            """,
            (agent, record_id, user_id, workspace_id, title),
        )

    def conversation(self, agent, record_id, user_id, conversation_id):
        return self._row(
            """
            SELECT * FROM chat_conversations
            WHERE id = %s::uuid AND agent = %s AND record_id = %s AND user_id = %s
            """,
            (conversation_id, agent, record_id, user_id),
        )

    def conversations(self, agent, record_id, user_id, limit=100):
        rows = self._rows(
            """
            SELECT c.id, c.title, c.created_at, c.updated_at,
                   COUNT(*) FILTER (WHERE m.role = 'user') AS question_count,
                   (SELECT a.content FROM chat_messages a
                     WHERE a.conversation_id = c.id AND a.role = 'assistant'
                     ORDER BY a.seq DESC LIMIT 1) AS last_answer,
                   (SELECT q.content FROM chat_messages q
                     WHERE q.conversation_id = c.id AND q.role = 'user'
                     ORDER BY q.seq LIMIT 1) AS first_question
            FROM chat_conversations c
            JOIN chat_messages m ON m.conversation_id = c.id AND m.role IN ('user', 'assistant')
            WHERE c.agent = %s AND c.record_id = %s AND c.user_id = %s
            GROUP BY c.id
            ORDER BY c.updated_at DESC
            LIMIT %s
            """,
            (agent, record_id, user_id, limit),
        )
        return [
            {
                "id": row["id"],
                "title": row["title"] or short_title(row["first_question"] or ""),
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
                "question_count": row["question_count"],
                "preview": (row["last_answer"] or "")[:PREVIEW_CHARS],
            }
            for row in rows
        ]

    def set_title(self, conversation_id, title):
        self._rows(
            "UPDATE chat_conversations SET title = %s WHERE id = %s::uuid RETURNING id",
            (title, conversation_id),
        )

    def delete_conversation(self, conversation_id):
        return bool(
            self._rows(
                "DELETE FROM chat_conversations WHERE id = %s::uuid RETURNING id",
                (conversation_id,),
            )
        )

    def add_message(self, conversation_id, role, content, **fields):
        row = self._row(
            """
            INSERT INTO chat_messages
                (conversation_id, role, content, target_key, target_ref, action, version_id, attachment_ids, meta)
            VALUES (%s::uuid, %s, %s, %s, %s, %s, %s::uuid, %s::jsonb, %s::jsonb)
            RETURNING *
            """,
            (
                conversation_id,
                role,
                content,
                fields.get("target_key"),
                fields.get("target_ref"),
                fields.get("action"),
                fields.get("version_id"),
                json.dumps(fields.get("attachment_ids") or []),
                json.dumps(fields.get("meta") or {}),
            ),
        )
        if role in CONVERSATION_ROLES:
            self._rows(
                "UPDATE chat_conversations SET updated_at = now() WHERE id = %s::uuid RETURNING id",
                (conversation_id,),
            )
        return row

    def messages(self, conversation_id, limit=50):
        return self._rows(
            """
            SELECT * FROM (
                SELECT * FROM chat_messages
                WHERE conversation_id = %s::uuid
                ORDER BY seq DESC
                LIMIT %s
            ) recent
            ORDER BY seq
            """,
            (conversation_id, limit),
        )

    def add_proposal(self, **fields):
        values = {key: fields.get(key) for key in _PROPOSAL_FIELDS}
        values["id"] = values["id"] or str(uuid.uuid4())
        return self._row(
            """
            INSERT INTO chat_proposals
                (id, agent, record_id, conversation_id, user_id, message_id, explanation, changes)
            VALUES (%s::uuid, %s, %s, %s::uuid, %s, %s::uuid, %s, %s::jsonb)
            RETURNING *
            """,
            (
                values["id"],
                values["agent"],
                values["record_id"],
                values["conversation_id"],
                values["user_id"],
                values["message_id"],
                values["explanation"] or "",
                json.dumps(values["changes"] or []),
            ),
        )

    def proposal(self, agent, record_id, proposal_id):
        return self._row(
            "SELECT * FROM chat_proposals WHERE id = %s::uuid AND agent = %s AND record_id = %s",
            (proposal_id, agent, record_id),
        )

    def proposals(self, agent, record_id, ids):
        if not ids:
            return []
        return self._rows(
            "SELECT * FROM chat_proposals WHERE agent = %s AND record_id = %s AND id = ANY(%s::uuid[])",
            (agent, record_id, list(ids)),
        )

    def resolve_proposal(self, proposal_id, status, expected="pending", changes=None):
        return bool(
            self._rows(
                """
            UPDATE chat_proposals
            SET status = %s, resolved_at = now(), changes = COALESCE(%s::jsonb, changes)
            WHERE id = %s::uuid AND status = %s
            RETURNING id
            """,
                (status, json.dumps(changes) if changes is not None else None, proposal_id, expected),
            )
        )

    def add_attachment(self, **fields):
        return self._row(
            f"""
            INSERT INTO chat_attachments ({", ".join(_ATTACHMENT_FIELDS)})
            VALUES ({", ".join(["%s"] * len(_ATTACHMENT_FIELDS))})
            RETURNING *
            """,
            tuple(fields.get(key) for key in _ATTACHMENT_FIELDS),
        )

    def attachments(self, agent, record_id, user_id, ids):
        if not ids:
            return []
        return self._rows(
            """
            SELECT * FROM chat_attachments
            WHERE agent = %s AND record_id = %s AND user_id = %s AND id = ANY(%s::uuid[])
            """,
            (agent, record_id, user_id, list(ids)),
        )

    def add_version(self, **fields):
        return self._row(
            """
            INSERT INTO chat_versions
                (agent, record_id, target_key, target_ref, text, source, created_by, message_id)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s::uuid)
            RETURNING *
            """,
            tuple(fields.get(key) for key in _VERSION_FIELDS),
        )

    def versions(self, agent, record_id, target_key, target_ref, limit=50):
        return self._rows(
            """
            SELECT * FROM chat_versions
            WHERE agent = %s AND record_id = %s AND target_key = %s
              AND COALESCE(target_ref, '') = COALESCE(%s, '')
            ORDER BY seq DESC
            LIMIT %s
            """,
            (agent, record_id, target_key, target_ref, limit),
        )

    def version(self, agent, record_id, version_id):
        return self._row(
            "SELECT * FROM chat_versions WHERE agent = %s AND record_id = %s AND id = %s::uuid",
            (agent, record_id, version_id),
        )

    def originals(self, agent, record_id):
        return self._rows(
            """
            SELECT DISTINCT ON (target_key, COALESCE(target_ref, '')) *
            FROM chat_versions
            WHERE agent = %s AND record_id = %s AND source = 'original'
            ORDER BY target_key, COALESCE(target_ref, ''), seq
            """,
            (agent, record_id),
        )
