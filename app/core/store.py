"""File-backed store: one JSON file per collection, written atomically.

Layout (``DATA_DIR``)::

    _meta.json             schema version + flags (e.g. demo_seeded)
    patients.json          {"collection": "patients", "schema_version": 2, "records": [...]}
    orders.json
    ...

All access goes through ``read()`` / ``update(fn)`` so business code never
touches files. ``update`` holds a process-wide file lock, runs ``fn`` against
the loaded data and rewrites only the collections that changed. Swapping this
class for a SQL-backed one is the whole "move to a database" story; the
schema registry in ``schema.py`` already describes the tables.
"""
import json
import os
import tempfile
from pathlib import Path
from typing import Any

from filelock import FileLock

from app.core.schema import COLLECTIONS, SCHEMA_VERSION, empty_store


class Store:
    def __init__(self, directory: str, legacy_file: str | None = None, registry=None, tenant_id: str | None = None):
        self.registry = registry if registry is not None else COLLECTIONS
        self.tenant_id = tenant_id
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        self._legacy = Path(legacy_file) if legacy_file else None
        self._migrate_legacy()

    # ------------------------------------------------------------ plumbing
    def _lock(self) -> FileLock:
        return FileLock(str(self.dir / ".lock"), timeout=10)

    def _file(self, name: str) -> Path:
        return self.dir / f"{name}.json"

    def _write_atomic(self, path: Path, payload: Any) -> None:
        fd, temp_name = tempfile.mkstemp(dir=self.dir, prefix=path.name + ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=False)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, path)
        finally:
            if os.path.exists(temp_name):
                os.unlink(temp_name)

    def _read_collection(self, name: str):
        coll = self.registry[name]
        path = self._file(name)
        if not path.exists():
            return dict(coll.default) if coll.kind == "singleton" else []
        try:
            with path.open(encoding="utf-8") as source:
                payload = json.load(source)
        except (json.JSONDecodeError, OSError) as exc:
            raise RuntimeError(f"Unable to read {path}: {exc}") from exc
        body = payload.get("records") if isinstance(payload, dict) else None
        expected = dict if coll.kind == "singleton" else list
        if not isinstance(body, expected):
            raise RuntimeError(
                f"Collection '{name}' must contain "
                f"{'an object' if expected is dict else 'an array'} under 'records'."
            )
        if coll.kind == "singleton":
            return {**coll.default, **body}
        return body

    def _read_unlocked(self) -> dict[str, Any]:
        data = {name: self._read_collection(name) for name in self.registry}
        meta_path = self.dir / "_meta.json"
        if meta_path.exists():
            with meta_path.open(encoding="utf-8") as source:
                meta = json.load(source)
            for key, value in meta.items():
                if key != "schema_version":
                    data[key] = value
        return data

    @staticmethod
    def _dump(value) -> str:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)

    # --------------------------------------------------------------- public
    def read(self) -> dict[str, Any]:
        with self._lock():
            return self._read_unlocked()

    def update(self, operation):
        with self._lock():
            data = self._read_unlocked()
            before = {key: self._dump(value) for key, value in data.items()}
            result = operation(data)
            for name in self.registry:
                if self._dump(data[name]) != before[name] or not self._file(name).exists():
                    self._write_atomic(
                        self._file(name),
                        {"collection": name, "schema_version": SCHEMA_VERSION,
                         "records": data[name]},
                    )
            meta = {key: value for key, value in data.items() if key not in self.registry}
            meta["schema_version"] = SCHEMA_VERSION
            old_meta = {k: v for k, v in before.items() if k not in self.registry}
            if not (self.dir / "_meta.json").exists() or any(
                self._dump(meta.get(k)) != old_meta.get(k) for k in set(meta) | set(old_meta)
                if k != "schema_version"
            ):
                self._write_atomic(self.dir / "_meta.json", meta)
            return result

    # ------------------------------------------------------------ migration
    def _migrate_legacy(self) -> None:
        """Import the pre-v2 single ``store.json`` the first time a directory is used."""
        if not self._legacy or not self._legacy.exists() or any(self.dir.glob("*.json")):
            return
        with self._legacy.open(encoding="utf-8") as source:
            legacy = json.load(source)
        if not isinstance(legacy, dict):
            raise RuntimeError("Legacy data store root must be a JSON object.")
        with self._lock():
            for name, value in {**empty_store(self.registry), **legacy}.items():
                if name in self.registry:
                    self._write_atomic(
                        self._file(name),
                        {"collection": name, "schema_version": SCHEMA_VERSION, "records": value},
                    )
            meta = {k: v for k, v in legacy.items() if k not in self.registry}
            meta["schema_version"] = SCHEMA_VERSION
            self._write_atomic(self.dir / "_meta.json", meta)
        self._legacy.rename(self._legacy.with_name(self._legacy.name + ".migrated"))
