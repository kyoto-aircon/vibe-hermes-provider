"""Persistent, credential-scoped model catalog for the Vibe provider.

Only non-secret model metadata is stored. The credential fingerprint is hashed
before it reaches disk, and a different fingerprint cannot read the snapshot.
"""

from __future__ import annotations

import copy
import contextlib
import hashlib
import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Iterable

_SCHEMA_VERSION = 1
_EFFORTS = frozenset({"none", "minimal", "low", "medium", "high", "xhigh", "max"})
_LOCK_TIMEOUT_SECONDS = 5.0
_LOCK_POLL_SECONDS = 0.02
#: Hermes refuses to start an agent on a smaller window (``agent.model_metadata.MINIMUM_CONTEXT_LENGTH``).
MINIMUM_CONTEXT_LENGTH = 64_000
_VERSION_SUFFIX = re.compile(r"-(?:latest|\d[\d.]*)$")


@contextlib.contextmanager
def _file_lock(path: Path):
    """Serialize one cache's read-merge-write transaction across processes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if os.name == "nt" and os.fstat(descriptor).st_size == 0:
            os.write(descriptor, b"\0")
        if os.name == "nt":
            import msvcrt
            deadline = time.monotonic() + _LOCK_TIMEOUT_SECONDS
            while True:
                try:
                    os.lseek(descriptor, 0, os.SEEK_SET)
                    msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"timed out waiting for catalog lock: {path}")
                    time.sleep(_LOCK_POLL_SECONDS)
        else:
            import fcntl
            deadline = time.monotonic() + _LOCK_TIMEOUT_SECONDS
            while True:
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"timed out waiting for catalog lock: {path}")
                    time.sleep(_LOCK_POLL_SECONDS)
        yield
    finally:
        try:
            if os.name == "nt":
                import msvcrt
                os.lseek(descriptor, 0, os.SEEK_SET)
                msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(descriptor, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(descriptor)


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


def _family(model: str) -> str:
    """``mistral-medium-3-5`` and ``mistral-medium-latest`` -> ``mistral-medium``."""
    while (shorter := _VERSION_SUFFIX.sub("", model)) != model:
        model = shorter
    return model


def picker_rows(entries: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """The rows a picker shows: one per model, usable by Hermes, strongest first.

    Mistral lists every alias as its own model. Each group keeps its ``-latest`` id, from the
    family most of the group's names belong to. Hidden ids stay in the store and stay valid.
    """
    rows = [
        entry for entry in entries
        if not 0 < (entry.get("max_context_length") or 0) < MINIMUM_CONTEXT_LENGTH
    ]
    groups: list[list[dict[str, Any]]] = []
    placed: dict[str, list[dict[str, Any]]] = {}
    for entry in rows:
        group = placed.get(entry["id"])
        if group is None:
            group = []
            groups.append(group)
            for name in (entry["id"], *(entry.get("aliases") or ())):
                placed.setdefault(name, group)
        group.append(entry)

    def best(group: list[dict[str, Any]]) -> dict[str, Any]:
        families = [_family(entry["id"]) for entry in group]
        return min(group, key=lambda entry: (
            not entry["id"].endswith("-latest"), -families.count(_family(entry["id"])),
        ))

    # Stable sort: the vendor's order decides ties and rows without metadata.
    return sorted((best(group) for group in groups), key=lambda entry: (
        not (entry.get("capabilities") or {}).get("reasoning"), -(entry.get("max_context_length") or 0),
    ))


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
        self._disk_version: tuple[int, int] | None = None

    def _stat(self) -> tuple[int, int] | None:
        try:
            stat = self.cache_path.stat()
            return stat.st_mtime_ns, stat.st_size
        except OSError:
            return None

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
            # Before the read: a write landing in between is picked up by the next lookup.
            self._disk_version = self._stat()
            entries, fetched_at, learned = self._read_disk()
            self._entries = entries
            self._fetched_at = fetched_at
            self._learned_efforts = learned
            self._loaded = True
            return self

    def _ensure_loaded(self) -> None:
        """Read once, then again only when another process has replaced the file."""
        if not self._loaded or (version := self._stat()) is not None and version != self._disk_version:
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
                    levels = _efforts(entry.get("reasoning_efforts"))
                    if levels is None and entry["capabilities"].get("reasoning") is False:
                        return ()
                    return levels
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

    def _commit(self, mutate: Any) -> bool:
        """Reload under the cache lock, apply one mutation, and commit it atomically."""
        with self._lock:
            previous = (
                copy.deepcopy(self._entries), self._fetched_at,
                self._loaded, dict(self._learned_efforts),
            )
            try:
                with _file_lock(self.cache_path.with_name(self.cache_path.name + ".lock")):
                    self.load()
                    mutate()
                    if self._write():
                        return True
            except (OSError, TimeoutError):
                pass
            self._entries, self._fetched_at, self._loaded, self._learned_efforts = previous
            return False

    def replace(self, rows: Iterable[dict[str, Any]] | None, learned_efforts: dict[str, Any] | None = None, *, fetched_at: float | None = None) -> bool:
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

        def mutate() -> None:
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
            self._fetched_at = time.time() if fetched_at is None else float(fetched_at)
            self._loaded = True

        return self._commit(mutate)

    def remember_efforts(self, model: str, levels: Iterable[str] | None) -> bool:
        """Persist a learned vocabulary without changing catalog membership."""
        model = str(model or "").strip()
        if not model:
            return False
        efforts = _efforts(tuple(levels) if levels is not None else None)
        if efforts is None:
            return False

        def mutate() -> None:
            self._learned_efforts[model] = efforts
            for entry in self._entries:
                if entry["id"] == model:
                    entry["reasoning_efforts"] = list(efforts)

        return self._commit(mutate)

    def invalidate_memory(self) -> None:
        """Forget process state only; the next read restores the disk snapshot."""
        with self._lock:
            self._loaded = False
