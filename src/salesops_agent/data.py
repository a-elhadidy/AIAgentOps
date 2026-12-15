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

from pydantic import TypeAdapter, ValidationError

from .config import Settings
from .schemas import CRM_SCHEMAS

CRM_COLLECTIONS = tuple(CRM_SCHEMAS)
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

        self.accounts: list[dict[str, Any]] = self._load_validated("accounts")
        self.contacts: list[dict[str, Any]] = self._load_validated("contacts")
        self.opportunities: list[dict[str, Any]] = self._load_validated("opportunities")
        self.activities: list[dict[str, Any]] = self._load_validated("activities")
        self.support_tickets: list[dict[str, Any]] = self._load_validated("support_tickets")
        self.product_usage: list[dict[str, Any]] = self._load_validated("product_usage")
        self._check_integrity()

    def _load_validated(self, collection: str) -> list[dict[str, Any]]:
        """Load a collection and validate every record against its versioned schema.

        Records are kept as the original dicts, so tool outputs are unchanged.
        """
        path = self._path(collection)
        rows = load_json(path)
        try:
            TypeAdapter(list[CRM_SCHEMAS[collection]]).validate_python(rows)
        except ValidationError as exc:
            raise DataError(f"{path} does not match the {CRM_SCHEMAS[collection].__name__} schema:\n{exc}") from exc
        return rows

    def _check_integrity(self) -> None:
        """Unique IDs per collection, and every child record points at a known account."""
        id_fields = {"accounts": "account_id", "contacts": "contact_id", "opportunities": "opportunity_id",
                     "activities": "activity_id", "support_tickets": "ticket_id", "product_usage": "usage_id"}
        problems: list[str] = []
        for collection, id_field in id_fields.items():
            ids = [r[id_field] for r in getattr(self, collection)]
            dupes = sorted({i for i in ids if ids.count(i) > 1})
            if dupes:
                problems.append(f"duplicate {id_field} in {collection}: {dupes[:5]}")
        known = {a["account_id"] for a in self.accounts}
        for collection in CRM_COLLECTIONS[1:]:
            orphans = sorted({r["account_id"] for r in getattr(self, collection)} - known)
            if orphans:
                problems.append(f"{collection} reference unknown accounts: {orphans[:5]}")
        if problems:
            raise DataError("CRM data integrity check failed: " + "; ".join(problems))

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

    def accounts_mentioned(self, text: str) -> set[str]:
        """IDs of the accounts a request names, by name (normalized, whole words) or by ID.

        Used as the task scope by the tool guardrail. Empty means the request
        names no specific account (e.g. a pipeline-wide question).
        """
        padded = f" {normalize_lookup_text(text)} "
        found = {a["account_id"] for a in self.accounts if f" {normalize_lookup_text(a['name'])} " in padded}
        for candidate in re.findall(r"\bA\d{3}\b", text, flags=re.IGNORECASE):
            account = self.find_account_by_id(candidate)
            if account:
                found.add(account["account_id"])
        return found

    def contact_by_email(self, email: str) -> dict[str, Any] | None:
        wanted = email.strip().lower()
        return next((c for c in self.contacts if c["email"].lower() == wanted), None)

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
