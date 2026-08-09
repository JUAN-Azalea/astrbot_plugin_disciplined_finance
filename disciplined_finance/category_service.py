from __future__ import annotations

from typing import Any

from .domain import FinanceError
from .storage import Storage


class CategoryService:
    def __init__(self, storage: Storage):
        self.storage = storage

    def list(self, ledger_id: int) -> list[dict[str, Any]]:
        return self.storage.list_categories(ledger_id)

    def rename(self, ledger_id: int, category_id: int, name: str) -> None:
        if not name.strip():
            raise FinanceError("分类名称不能为空。")
        self.storage.rename_category(ledger_id, category_id, name)

    def merge(self, ledger_id: int, source_id: int, target_id: int) -> None:
        self.storage.merge_categories(ledger_id, source_id, target_id)

    def archive(self, ledger_id: int, category_id: int) -> None:
        self.storage.archive_category(ledger_id, category_id)

