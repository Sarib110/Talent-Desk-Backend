from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Optional


@dataclass(frozen=True)
class TargetSpec:
    key: str
    label: str
    needs_ref: bool = False
    value: bool = False
    hint: str = ""
    markdown: bool = False
    clearable: bool = False


@dataclass(frozen=True)
class EditableItem:
    key: str
    ref: Optional[str]
    label: str
    text: str


@dataclass(frozen=True)
class RowColumn:
    title: str
    reads: str
    cells: tuple[EditableItem, ...]


@dataclass(frozen=True)
class PageRow:
    name: str
    columns: tuple[RowColumn, ...]
    shared: tuple[EditableItem, ...] = ()

    def texts(self) -> set[tuple[str, Optional[str]]]:
        return {(cell.key, cell.ref) for column in self.columns for cell in column.cells}


class AgentChatAdapter(ABC):
    agent: str = ""
    record_label: str = "record"
    assistant_name: str = "the assistant"
    prompt_intro: Optional[str] = None
    value_rules: Optional[str] = None
    restore_checks_current: bool = False
    model: Optional[str] = None
    thinking_level: Optional[str] = None
    page_labels: dict[str, str] = {}
    searchable: bool = False
    viewable: bool = False

    def normalize_record_id(self, record_id: str) -> str:
        return (record_id or "").strip()

    @abstractmethod
    def check_access(self, user: Any, record_id: str) -> Any: ...

    @abstractmethod
    def targets(self) -> list[TargetSpec]: ...

    @abstractmethod
    def load_text(self, scope: Any, record_id: str, key: str, ref: Optional[str]) -> str: ...

    @abstractmethod
    def save_text(self, scope: Any, record_id: str, key: str, ref: Optional[str], text: str) -> None: ...

    def normal_text(self, key: str, text: str) -> str:
        return text

    def row_of(self, items: list[EditableItem], key: str, ref: Optional[str]) -> Optional[PageRow]:
        return None

    @abstractmethod
    def context(self, scope: Any, record_id: str, query: str, passages: bool = True) -> str: ...

    def documents_text(self, scope: Any, record_id: str) -> str:
        return ""

    def search(self, scope: Any, record_id: str, query: str) -> str:
        return ""

    def page_text(self, scope: Any, record_id: str, document: str, pages: list[int]) -> str:
        return ""

    def page_view(self, scope: Any, record_id: str, document: str, pages: list[int]) -> Optional[tuple[str, bytes]]:
        return None

    def editable_items(self, scope: Any, record_id: str) -> list[EditableItem]:
        return [
            EditableItem(spec.key, None, spec.label, self.load_text(scope, record_id, spec.key, None))
            for spec in self.targets()
            if not spec.needs_ref
        ]

    def documents(self, scope: Any, record_id: str) -> list[dict]:
        return []

    def storage_bucket(self) -> Optional[str]:
        return None

    def target(self, key: str) -> Optional[TargetSpec]:
        return next((spec for spec in self.targets() if spec.key == key), None)
