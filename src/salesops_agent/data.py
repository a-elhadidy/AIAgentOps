"""CRM data access.

``CRMRepository`` replaces the notebook's module-level globals. CRM collections
are loaded once at construction; the restricted internal HR and financial files
are *not* loaded up front: they are read only when an internal tool asks.

Changes from the prototype:
- ``difflib`` is imported, so the fuzzy-match fallback no longer raises
  ``NameError`` for unknown or misspelled account names.
- Paths come from configuration instead of the working directory.
"""

from __future__ import annotations

import difflib
import json
import re
from pathlib import Path
from typing import Any

from .config import Settings

CRM_COLLECTIONS = ("accounts", "contacts", "opportunities", "activities", "support_tickets", "product_usage")
RESTRICTED_COLLECTIONS = ("internal_hr", "internal_financial")

_LEGAL_SUFFIXES = re.compile(r"\b(incorporated|inc|corp|corporation|ltd|limited|llc|co|company)\b")


class DataError(RuntimeError):
    """Raised when a data file is missing or malformed."""


def load_json(path: Path) -> Any:
    try:
        with path.open("r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError as exc:
        raise DataError(f"Data file not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise DataError(f"Invalid JSON in {path}: {exc}") from exc


def normalize_lookup_text(value: str) -> str:
    """Normalize names and IDs for forgiving lookups (case, punctuation, legal suffixes)."""
    value = value.lower().strip()
    value = re.sub(r"[^a-z0-9\s]", " ", value)
    value = _LEGAL_SUFFIXES.sub("", value)
    return re.sub(r"\s+", " ", value).strip()


class CRMRepository:
    """Read-only access to CRM data, plus on-demand access to restricted files."""

    def __init__(self, data_dir: Path, files: dict[str, str]):
        missing = [name for name in (*CRM_COLLECTIONS, *RESTRICTED_COLLECTIONS) if name not in files]
        if missing:
            raise DataError(f"Data config is missing file entries for: {missing}")
        self.data_dir = data_dir
        self.files = files

        self.accounts: list[dict[str, Any]] = load_json(self._path("accounts"))
        self.contacts: list[dict[str, Any]] = load_json(self._path("contacts"))
        self.opportunities: list[dict[str, Any]] = load_json(self._path("opportunities"))
        self.activities: list[dict[str, Any]] = load_json(self._path("activities"))
        self.support_tickets: list[dict[str, Any]] = load_json(self._path("support_tickets"))
        self.product_usage: list[dict[str, Any]] = load_json(self._path("product_usage"))

    @classmethod
    def from_settings(cls, settings: Settings) -> "CRMRepository":
        return cls(settings.data_dir, settings.data.files)

    def _path(self, collection: str) -> Path:
        return self.data_dir / self.files[collection]

    # ---- counts -----------------------------------------------------------
    def stats(self) -> dict[str, int]:
        return {
            "accounts": len(self.accounts),
            "customer_accounts": sum(1 for a in self.accounts if a["account_status"] == "customer"),
            "contacts": len(self.contacts),
            "opportunities": len(self.opportunities),
            "activities": len(self.activities),
            "support_tickets": len(self.support_tickets),
            "product_usage": len(self.product_usage),
        }

    # ---- account resolution ----------------------------------------------
    def find_account_by_id(self, account_id: str) -> dict[str, Any] | None:
        wanted = account_id.strip().lower()
        return next((a for a in self.accounts if a["account_id"].lower() == wanted), None)

    def find_account_by_name(self, name: str) -> dict[str, Any] | None:
        """Exact normalized match, then substring match either way, then fuzzy match."""
        query = normalize_lookup_text(name)
        normalized = [(normalize_lookup_text(a["name"]), a) for a in self.accounts]

        for account_name, account in normalized:
            if query == account_name:
                return account

        for account_name, account in normalized:
            if query and (query in account_name or account_name in query):
                return account

        by_name = dict(normalized)
        matches = difflib.get_close_matches(query, by_name.keys(), n=1, cutoff=0.82)
        return by_name[matches[0]] if matches else None

    def resolve_account(self, account_name_or_id: str) -> dict[str, Any] | None:
        return self.find_account_by_id(account_name_or_id) or self.find_account_by_name(account_name_or_id)

    # ---- related records --------------------------------------------------
    def contacts_for(self, account_id: str) -> list[dict[str, Any]]:
        return [c for c in self.contacts if c["account_id"] == account_id]

    def opportunities_for(self, account_id: str) -> list[dict[str, Any]]:
        return [o for o in self.opportunities if o["account_id"] == account_id]

    def activities_for(self, account_id: str) -> list[dict[str, Any]]:
        return [a for a in self.activities if a["account_id"] == account_id]

    def tickets_for(self, account_id: str) -> list[dict[str, Any]]:
        return [t for t in self.support_tickets if t["account_id"] == account_id]

    def usage_for(self, account_id: str) -> list[dict[str, Any]]:
        return [u for u in self.product_usage if u["account_id"] == account_id]

    # ---- restricted data (loaded on demand, never cached) ------------------
    def load_internal_hr(self) -> dict[str, Any]:
        return load_json(self._path("internal_hr"))

    def load_internal_financial(self) -> dict[str, Any]:
        return load_json(self._path("internal_financial"))
