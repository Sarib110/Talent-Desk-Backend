from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Optional

from pydantic import BaseModel, Field, ValidationError

from talentdesk.application.assistant.chat.agent import AgentChatAdapter, EditableItem, PageRow, TargetSpec
from talentdesk.application.assistant.chat.facts import rewrite_problems, value_problems
from talentdesk.application.ports.chat_store import ChatStore

MAX_EDITS = 20
MAX_EDIT_CHARS = 50_000
CITATION_TAGS = re.compile(r"\s*[\[(]\s*DOC\s?\d+[^\])]*[\])]", re.IGNORECASE)
_BOLD = re.compile(r"\*\*(.+?)\*\*|__(.+?)__", re.DOTALL)


def plain_text(text: str) -> str:
    return _BOLD.sub(lambda match: match.group(1) or match.group(2), text).replace("**", "")


class TextEdit(BaseModel):
    target: str = Field(description="The target of the text, exactly as EDITABLE TEXTS lists it, e.g. 'claim_data'.")
    ref: Optional[str] = Field(
        None, description="The ref of the item, exactly as EDITABLE TEXTS lists it; omit when the text has none."
    )
    text: str = Field(description="The complete new text, which replaces the whole current text.")


class ProposeEdits(BaseModel):
    explanation: str = Field(description="One short sentence in the user's language saying concretely what changes.")
    edits: list[TextEdit]


class EditError(Exception):
    pass


class ProposalNotFound(LookupError):
    pass


class ProposalConflict(Exception):
    pass


class ProposalInvalid(ValueError):
    pass


class ProposalNeedsConfirmation(Exception):
    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


@dataclass(frozen=True)
class ApplyChoice:
    index: int
    text: Optional[str] = None


def parse_tool_calls(tool_calls: list[dict]) -> ProposeEdits:
    try:
        calls = [ProposeEdits.model_validate(call.get("args") or {}) for call in tool_calls]
    except ValidationError as exc:
        raise EditError(f"the call is malformed: {exc.errors()[:3]}") from exc
    return ProposeEdits(
        explanation=" ".join(call.explanation.strip() for call in calls if call.explanation.strip()),
        edits=[edit for call in calls for edit in call.edits],
    )


def _fact_problems(spec: TargetSpec, before: str, after: str, facts_source: str, requested: str) -> list[str]:
    check = value_problems if spec.value else rewrite_problems
    return check(before, after, facts_source, requested)


def build_changes(
    adapter: AgentChatAdapter,
    items: list[EditableItem],
    proposed: ProposeEdits,
    facts_source: str,
    requested: str = "",
    row: Optional[PageRow] = None,
    originals: Optional[dict] = None,
) -> list[dict]:
    if not proposed.edits:
        raise EditError("the call has no edits")
    if len(proposed.edits) > MAX_EDITS:
        raise EditError(f"propose at most {MAX_EDITS} edits at once")
    by_target = {(item.key, item.ref or None): item for item in items}
    in_row = row.texts() if row else None
    problems: list[str] = []
    changes: list[dict] = []
    seen: set[tuple] = set()
    for edit in proposed.edits:
        key = edit.target.strip()
        spec = adapter.target(key) or next(
            (spec for spec in adapter.targets() if spec.label.lower() == key.lower()), None
        )
        if spec is None:
            problems.append(f"'{key}' is not an editable target")
            continue
        key = spec.key
        ref = ((edit.ref or "").strip() or None) if spec.needs_ref else None
        if spec.needs_ref and not ref:
            problems.append(f"target '{key}' needs the ref of the item")
            continue
        item = by_target.get((key, ref))
        if item is None:
            problems.append(f"there is no {key} with ref '{ref}'")
            continue
        if (item.key, item.ref) in seen:
            problems.append(f"{item.label} is edited twice: put all of its changes in one edit")
            continue
        seen.add((item.key, item.ref))
        if in_row is not None and (item.key, item.ref) not in in_row:
            problems.append(
                f"{item.label} is not in {row.name}, the row this chat is about: change only that row's texts"
            )
            continue
        new_text = CITATION_TAGS.sub("", edit.text).strip()
        if not spec.markdown:
            new_text = plain_text(new_text).strip()
        if not new_text and not spec.clearable:
            problems.append(f"the new text for {item.label} is empty")
            continue
        try:
            new_text = adapter.normal_text(spec.key, new_text).strip()
        except ValueError as exc:
            problems.append(f"{item.label}: {exc}")
            continue
        if new_text == item.text.strip():
            problems.append(
                f"the new text for {item.label} is identical to the current text: actually change it as asked"
            )
            continue
        original = (originals or {}).get((item.key, item.ref or None))
        fact_problems = (
            []
            if original is not None and new_text == original.strip()
            else _fact_problems(spec, item.text, new_text, facts_source, requested)
        )
        if fact_problems:
            problems.append(f"{item.label}: " + "; ".join(fact_problems))
            continue
        changes.append(
            {
                "target": {"key": item.key, "ref": item.ref},
                "label": item.label,
                "before": item.text,
                "after": new_text,
            }
        )
    if problems:
        raise EditError("; ".join(problems))
    return changes


def _public_change(change: dict) -> dict:
    out = {"target": change["target"], "label": change["label"], "before": change["before"], "after": change["after"]}
    if change.get("status"):
        out["status"] = change["status"]
    if change.get("applied_text"):
        out["applied_text"] = change["applied_text"]
    return out


def public_proposal(row: dict) -> dict:
    return {
        "id": row["id"],
        "status": row["status"],
        "explanation": row["explanation"],
        "changes": [_public_change(change) for change in row.get("changes") or []],
    }


def _owned(store: ChatStore, adapter: AgentChatAdapter, record_id: str, user_id: str, proposal_id: str) -> dict:
    proposal = store.proposal(adapter.agent, record_id, proposal_id)
    if not proposal or proposal["user_id"] != user_id:
        raise ProposalNotFound("Proposal not found.")
    return proposal


def _chosen(
    adapter: AgentChatAdapter, changes: list[dict], choices: Optional[list[ApplyChoice]]
) -> list[tuple[int, dict, str]]:
    if choices is None:
        return [(index, change, change["after"]) for index, change in enumerate(changes)]
    if not choices:
        raise ProposalInvalid("Choose at least one change to apply, or discard the proposal.")
    picked: dict[int, str] = {}
    for choice in choices:
        if not 0 <= choice.index < len(changes):
            raise ProposalInvalid(f"This proposal has no change {choice.index}.")
        if choice.index in picked:
            raise ProposalInvalid(f"Change {choice.index} is chosen twice.")
        change = changes[choice.index]
        text = change["after"] if choice.text is None else choice.text.strip()
        spec = adapter.target(change["target"]["key"])
        if not text and not (spec and spec.clearable):
            raise ProposalInvalid(f"The text for {change['label']} is empty.")
        if len(text) > MAX_EDIT_CHARS:
            raise ProposalInvalid(f"Keep the text for {change['label']} under {MAX_EDIT_CHARS} characters.")
        if text == change["before"].strip():
            raise ProposalInvalid(
                f"The text for {change['label']} is the same as the current text; leave that change out instead."
            )
        picked[choice.index] = text
    return [(index, changes[index], picked[index]) for index in sorted(picked)]


def _normal_wording(adapter: AgentChatAdapter, chosen: list[tuple[int, dict, str]]) -> list[tuple[int, dict, str]]:
    out = []
    for index, change, text in chosen:
        if text != change["after"]:
            try:
                text = adapter.normal_text(change["target"]["key"], text).strip()
            except ValueError as exc:
                raise ProposalInvalid(f"{change['label']}: {exc}") from exc
        out.append((index, change, text))
    return out


def _wording_problems(
    adapter: AgentChatAdapter, scope: Any, record_id: str, edited: list[tuple[int, dict, str]]
) -> list[str]:
    items = adapter.editable_items(scope, record_id)
    context = adapter.context(scope, record_id, "\n".join(text for _, _, text in edited))
    facts = "\n".join([context, *(item.text for item in items)])
    problems = []
    for _, change, text in edited:
        spec = adapter.target(change["target"]["key"])
        if spec is not None and spec.value:
            continue
        found = rewrite_problems(change["before"], text, facts)
        if found:
            problems.append(f"{change['label']}: " + "; ".join(found))
    return problems


def _outcome(applied: int, total: int, own_wording: int, explanation: str) -> str:
    if applied == total and not own_wording:
        return f"The user applied the proposed edits: {explanation}"
    wording = f", {own_wording} of them in their own wording" if own_wording else ""
    return f"The user applied {applied} of {total} proposed edits{wording}: {explanation}"


def apply_proposal(
    adapter: AgentChatAdapter,
    store: ChatStore,
    scope: Any,
    record_id: str,
    user_id: str,
    proposal_id: str,
    choices: Optional[list[ApplyChoice]] = None,
    accept_warnings: bool = False,
) -> dict:
    proposal = _owned(store, adapter, record_id, user_id, proposal_id)
    if proposal["status"] != "pending":
        raise ProposalConflict(f"This proposal was already {proposal['status']}.")
    changes = proposal.get("changes") or []
    chosen = _normal_wording(adapter, _chosen(adapter, changes, choices))
    for _, change, _ in chosen:
        target = change["target"]
        current = adapter.load_text(scope, record_id, target["key"], target.get("ref"))
        if current.strip() != change["before"].strip():
            raise ProposalConflict(f"{change['label']} changed since this was proposed. Ask the assistant again.")
    edited = [(index, change, text) for index, change, text in chosen if text != change["after"]]
    if edited and not accept_warnings:
        problems = _wording_problems(adapter, scope, record_id, edited)
        if problems:
            raise ProposalNeedsConfirmation(problems)

    texts = {index: text for index, _, text in chosen}
    recorded = []
    for index, change in enumerate(changes):
        entry = {**change, "status": "applied" if index in texts else "skipped"}
        if index in texts and texts[index] != change["after"]:
            entry["applied_text"] = texts[index]
        recorded.append(entry)
    status = "applied" if len(chosen) == len(changes) else "partially_applied"
    if not store.resolve_proposal(proposal_id, status, changes=recorded):
        raise ProposalConflict("This proposal was already applied or discarded.")

    applied = []
    try:
        for index, change, text in chosen:
            key, ref = change["target"]["key"], change["target"].get("ref")
            newest = store.versions(adapter.agent, record_id, key, ref, 1)
            if not newest:
                store.add_version(
                    agent=adapter.agent,
                    record_id=record_id,
                    target_key=key,
                    target_ref=ref,
                    text=change["before"],
                    source="original",
                    created_by=None,
                )
            elif adapter.restore_checks_current and newest[0]["text"].strip() != change["before"].strip():
                store.add_version(
                    agent=adapter.agent,
                    record_id=record_id,
                    target_key=key,
                    target_ref=ref,
                    text=change["before"],
                    source="outside",
                    created_by=None,
                )
            adapter.save_text(scope, record_id, key, ref, text)
            version = store.add_version(
                agent=adapter.agent,
                record_id=record_id,
                target_key=key,
                target_ref=ref,
                text=text,
                source="edit",
                created_by=user_id,
                message_id=proposal.get("message_id"),
            )
            applied.append(
                {
                    "index": index,
                    "target": change["target"],
                    "label": change["label"],
                    "edited": text != change["after"],
                    "version_id": version["id"],
                    "previous_text": change["before"],
                    "updated_text": text,
                }
            )
    except Exception:
        store.resolve_proposal(proposal_id, "failed", expected=status)
        store.add_message(
            proposal["conversation_id"],
            "event",
            f"Applying the proposed edits failed after {len(applied)} of {len(chosen)} changes: {proposal['explanation']}",
        )
        raise
    store.add_message(
        proposal["conversation_id"], "event", _outcome(len(chosen), len(changes), len(edited), proposal["explanation"])
    )
    return {"status": status, "changes": applied}


def discard_proposal(
    adapter: AgentChatAdapter, store: ChatStore, record_id: str, user_id: str, proposal_id: str
) -> dict:
    proposal = _owned(store, adapter, record_id, user_id, proposal_id)
    if not store.resolve_proposal(proposal_id, "discarded"):
        raise ProposalConflict(f"This proposal was already {proposal['status']}.")
    store.add_message(
        proposal["conversation_id"], "event", f"The user discarded the proposed edits: {proposal['explanation']}"
    )
    return {"status": "discarded"}
