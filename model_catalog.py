"""Persistent, credential-scoped model catalog for the Vibe provider.

Only non-secret model metadata is stored. The credential fingerprint is hashed
before it reaches disk, and a different fingerprint cannot read the snapshot.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Iterable

_SCHEMA_VERSION = 1
_EFFORTS = frozenset({"none", "minimal", "low", "medium", "high", "xhigh", "max"})


def _fingerprint_hash(value: str) -> str:
    return hashlib.blake2b(str(value).encode("utf-8"), digest_size=16).hexdigest()


def _efforts(value: Any) -> tuple[str, ...] | None:
    if value is None:
        return None
    if not isinstance(value, (list, tuple)):
        return None
    levels = tuple(
        level for item in value
        if isinstance(item, str)
        and (level := item.strip().lower()) in _EFFORTS
    )
    return tuple(dict.fromkeys(levels))


def _normalize_row(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    model_id = raw.get("id")
    if not isinstance(model_id, str) or not model_id.strip():
        return None
    model_id = model_id.strip()
    capabilities = raw.get("capabilities")
    if not isinstance(capabilities, dict):
        capabilities = {}
    label = raw.get("label")
    vendor_name = raw.get("name")
    if (not isinstance(label, str) or not label.strip()) and isinstance(vendor_name, str) and vendor_name.strip():
        label = vendor_name
    if not isinstance(label, str) or not label.strip():
        label = model_id.replace("-", " ").replace("_", " ").title()
    note = raw.get("note")
    if not isinstance(note, str) or not note.strip():
        parts = []
        if isinstance(context := raw.get("max_context_length"), int) and not isinstance(context, bool) and context > 0:
            parts.append(f"{context // 1000}k ctx" if context < 1_000_000 else f"{context // 1_000_000}M ctx")
        if capabilities.get("vision"):
            parts.append("vision")
        if capabilities.get("reasoning"):
            parts.append("reasoning")
        if raw.get("deprecation"):
            parts.append("deprecated")
        note = " · ".join(parts)
    normalized = {
        "id": model_id,
        "label": label.strip() if isinstance(label, str) and label.strip() else model_id,
        "note": note.strip() if isinstance(note, str) else "",
        "capabilities": {
            str(key): bool(value) for key, value in capabilities.items()
            if isinstance(value, bool)
        },
    }
    context = raw.get("max_context_length")
    if isinstance(context, int) and not isinstance(context, bool) and context > 0:
        normalized["max_context_length"] = context
    if raw.get("deprecation"):
        normalized["deprecation"] = str(raw["deprecation"])
    aliases = raw.get("aliases")
    if isinstance(aliases, (list, tuple)):
        normalized["aliases"] = [str(alias) for alias in aliases if str(alias).strip()]
    if raw.get("seeded_from_core") is True:
        normalized["seeded_from_core"] = True
    efforts = _efforts(raw.get("reasoning_efforts"))
    if efforts is not None:
        normalized["reasoning_efforts"] = list(efforts)
    return normalized


class ModelCatalogStore:
    """One JSON snapshot belonging to one Hermes profile and credential."""

    def __init__(self, cache_path: str | os.PathLike[str], fingerprint: str) -> None:
        self.cache_path = Path(cache_path)
        self._fingerprint = _fingerprint_hash(fingerprint)
        self._lock = threading.RLock()
        self._entries: list[dict[str, Any]] = []
        self._learned_efforts: dict[str, tuple[str, ...]] = {}
        self._loaded = False
        self._fetched_at = 0.0

    def _read_disk(self) -> tuple[list[dict[str, Any]], float, dict[str, tuple[str, ...]]]:
        try:
            payload = json.loads(self.cache_path.read_text(encoding="utf-8-sig"))
            if (
                payload.get("version") != _SCHEMA_VERSION
                or payload.get("fingerprint") != self._fingerprint
                or not isinstance(payload.get("models"), list)
                or not isinstance(payload.get("learned_efforts", {}), dict)
            ):
                return [], 0.0, {}
            rows = [_normalize_row(raw) for raw in payload["models"]]
            if any(row is None for row in rows):
                return [], 0.0, {}
            entries = [row for row in rows if row is not None]
            if len({row["id"] for row in entries}) != len(entries):
                return [], 0.0, {}
            fetched_at = payload.get("fetched_at")
            learned = {}
            published = payload.get("learned_efforts", {})
            for model, levels in published.items():
                if isinstance(model, str) and model.strip():
                    efforts = _efforts(levels)
                    if efforts is not None:
                        learned[model.strip()] = efforts
            if not entries and not learned:
                return [], 0.0, {}
            timestamp = float(fetched_at) if isinstance(fetched_at, (int, float)) and not isinstance(fetched_at, bool) else 0.0
            return entries, timestamp, learned
        except (OSError, ValueError, TypeError, AttributeError, json.JSONDecodeError):
            return [], 0.0, {}

    def load(self) -> "ModelCatalogStore":
        with self._lock:
            entries, fetched_at, learned = self._read_disk()
            self._entries = entries
            self._fetched_at = fetched_at
            self._learned_efforts = learned
            self._loaded = True
            return self

    def _ensure_loaded(self) -> None:
        if not self._loaded:
            self.load()

    def entries(self) -> list[dict[str, Any]]:
        with self._lock:
            self._ensure_loaded()
            return copy.deepcopy(self._entries)

    def ids(self) -> list[str]:
        return [entry["id"] for entry in self.entries()]

    def efforts(self, model: str) -> tuple[str, ...] | None:
        model = str(model or "").strip()
        with self._lock:
            self._ensure_loaded()
            if model in self._learned_efforts:
                return self._learned_efforts[model]
            for entry in self._entries:
                if entry["id"] == model:
                    return _efforts(entry.get("reasoning_efforts"))
        return None

    def _write(self) -> bool:
        temporary = self.cache_path.with_name(f".{self.cache_path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            try:
                existing = json.loads(self.cache_path.read_text(encoding="utf-8-sig"))
            except FileNotFoundError:
                existing = None
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                existing = None
            if isinstance(existing, dict):
                existing_fingerprint = existing.get("fingerprint")
                if isinstance(existing_fingerprint, str) and existing_fingerprint != self._fingerprint:
                    return False
            payload = {
                "version": _SCHEMA_VERSION,
                "fingerprint": self._fingerprint,
                "fetched_at": self._fetched_at,
                "models": self._entries,
                "learned_efforts": self._learned_efforts,
            }
            temporary.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
            temporary.replace(self.cache_path)
            return True
        except OSError:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
            return False

    def replace(self, rows: Iterable[dict[str, Any]] | None, learned_efforts: dict[str, Any] | None = None) -> bool:
        """Atomically replace the snapshot; invalid input leaves the old one intact."""
        if rows is None:
            return False
        normalized = [_normalize_row(raw) for raw in rows]
        if not normalized or any(row is None for row in normalized):
            return False
        entries = [row for row in normalized if row is not None]
        ids = [row["id"] for row in entries]
        if len(set(ids)) != len(ids):
            return False
        learned = dict(learned_efforts) if isinstance(learned_efforts, dict) else {}
        with self._lock:
            self._ensure_loaded()
            previous = (self._entries, self._fetched_at, self._loaded, self._learned_efforts)
            retained_learned = dict(self._learned_efforts)
            for entry in entries:
                model = entry["id"]
                if "reasoning_efforts" in entry:
                    # A fresh authoritative catalog supersedes an older learned 400 response.
                    retained_learned[model] = tuple(entry["reasoning_efforts"])
                    learned.pop(model, None)
                elif model in learned:
                    efforts = _efforts(learned[model])
                    if efforts is not None:
                        entry["reasoning_efforts"] = list(efforts)
                        retained_learned[model] = efforts
                        learned.pop(model, None)
                elif model in retained_learned:
                    entry["reasoning_efforts"] = list(retained_learned[model])
            for model, levels in learned.items():
                model = str(model or "").strip()
                efforts = _efforts(levels)
                if model and efforts is not None:
                    retained_learned[model] = efforts
            self._entries = entries
            self._learned_efforts = retained_learned
            self._fetched_at = time.time()
            self._loaded = True
            if not self._write():
                self._entries, self._fetched_at, self._loaded, self._learned_efforts = previous
                return False
            return True

    def remember_efforts(self, model: str, levels: Iterable[str] | None) -> bool:
        """Persist a learned vocabulary without changing catalog membership."""
        model = str(model or "").strip()
        if not model:
            return False
        efforts = _efforts(tuple(levels) if levels is not None else None)
        if efforts is None:
            return False
        with self._lock:
            self._ensure_loaded()
            previous_entries = copy.deepcopy(self._entries)
            previous_learned = dict(self._learned_efforts)
            self._learned_efforts[model] = efforts
            for entry in self._entries:
                if entry["id"] == model:
                    entry["reasoning_efforts"] = list(efforts)
            if self._write():
                return True
            self._entries = previous_entries
            self._learned_efforts = previous_learned
            return False

    def invalidate_memory(self) -> None:
        """Forget process state only; the next read can restore the disk snapshot."""
        with self._lock:
            self._entries = []
            self._learned_efforts = {}
            self._fetched_at = 0.0
            self._loaded = True
