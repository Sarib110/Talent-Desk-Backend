from __future__ import annotations

import json
from typing import Optional

from langchain_core.messages import AIMessage, AIMessageChunk


def tool_call(explanation: str, edits: list[dict], call_id: str = "call_1") -> dict:
    return {"name": "ProposeEdits", "args": {"explanation": explanation, "edits": edits}, "id": call_id}


class ScriptedStreamLLM:
    def __init__(
        self,
        chunks: list[str],
        fail: Optional[Exception] = None,
        tool_calls: Optional[list[dict]] = None,
        retry: Optional[AIMessage] = None,
        title: str = "Scripted title",
        then: Optional[list[tuple[list[str], list[dict]]]] = None,
        follow_ups: Optional[list[str]] = None,
    ) -> None:
        self.chunks = chunks
        self.fail = fail
        self.tool_calls = tool_calls or []
        self.retry = retry
        self.title = title
        self.then = list(then or [])
        self.follow_ups = follow_ups or []
        self.follow_ups_asked: Optional[list] = None
        self.messages: Optional[list] = None
        self.calls: list[list] = []
        self.tools: Optional[list] = None
        self.retried_with: Optional[list] = None

    def bind_tools(self, tools: list) -> "ScriptedStreamLLM":
        self.tools = tools
        return self

    async def astream(self, messages):
        if self.messages is None:
            self.messages = messages
        self.calls.append(list(messages))
        if self.fail:
            raise self.fail
        rounds = [(self.chunks, self.tool_calls), *self.then]
        chunks, tool_calls = rounds[min(len(self.calls), len(rounds)) - 1]
        for chunk in chunks:
            yield AIMessageChunk(content=chunk)
        for index, call in enumerate(tool_calls):
            yield AIMessageChunk(
                content="",
                tool_call_chunks=[
                    {
                        "name": call["name"],
                        "args": json.dumps(call["args"]),
                        "id": call.get("id"),
                        "index": index,
                    }
                ],
            )

    async def ainvoke(self, messages):
        first = messages[0]
        system = first.get("content", "") if isinstance(first, dict) else getattr(first, "content", "")
        if "title of 2 to 6 words" in system:
            return AIMessage(content=self.title)
        if "Reply with only a JSON array" in system:
            self.follow_ups_asked = messages
            return AIMessage(content=json.dumps(self.follow_ups))
        self.retried_with = messages
        return self.retry if self.retry is not None else AIMessage(content="")


class MemoryAuditLog:
    def __init__(self):
        self.entries = []

    async def record(self, entry):
        self.entries.append(dict(entry, id=len(self.entries) + 1))

    async def history(self, *, entity_type=None, entity_id=None, parent_id=None, actor=None, before_id=None, limit=100):
        rows = [
            e
            for e in reversed(self.entries)
            if (entity_type is None or e["entity_type"] == entity_type)
            and (entity_id is None or e["entity_id"] == entity_id)
            and (parent_id is None or e["parent_id"] == parent_id)
            and (actor is None or e["actor"] == actor)
            and (before_id is None or e["id"] < before_id)
        ]
        return rows[:limit]


def fake_request(method="POST", path="/api/test"):
    from starlette.requests import Request

    return Request(
        {
            "type": "http",
            "method": method,
            "path": path,
            "headers": [],
            "query_string": b"",
            "scheme": "http",
            "server": ("testserver", 80),
            "root_path": "",
        }
    )
