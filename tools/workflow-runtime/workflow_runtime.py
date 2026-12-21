#!/usr/bin/env python3
"""Small durable package state machine. It stores metadata; it never executes packages."""
from __future__ import annotations

import argparse
from contextlib import ExitStack, closing, contextmanager
import hashlib
import json
import os
import re
import secrets
import sqlite3
import stat
import sys
import time
import uuid
from pathlib import Path, PurePosixPath
from typing import Any, Callable


class WorkflowError(Exception):
    exit_code = 3


class ContractError(WorkflowError):
    exit_code = 2


class StorageError(WorkflowError):
    exit_code = 4


def canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _json(text: str, what: str) -> Any:
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise ContractError(f"{what} must be valid JSON: {exc}") from exc


class Workflow:
    """SQLite-backed state machine. Each mutation is a BEGIN IMMEDIATE transaction."""

    REQUIRED = {"task_id", "scope_version", "worker", "acceptor", "dependencies", "artifact_root", "package_ref"}
    PACKAGE_SPEC_KEYS = {"goal", "inputs", "acceptance", "write_bounds", "next_action"}
    PROPOSAL_TYPES = {"feature", "bug", "optimization", "followup"}
    PROPOSAL_PRIORITIES = {"low", "normal", "high", "urgent"}

    def __init__(self, state_path: str | os.PathLike[str]):
        if not state_path:
            raise ContractError("an explicit --state path is required")
        self.path = Path(state_path).expanduser().resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with closing(self._connect()) as db:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("PRAGMA synchronous=FULL")
                db.execute("""CREATE TABLE IF NOT EXISTS tasks (
                    task_id TEXT PRIMARY KEY, payload TEXT NOT NULL, status TEXT NOT NULL,
                    worker TEXT NOT NULL, acceptor TEXT NOT NULL, scope_version TEXT NOT NULL,
                    artifact_root TEXT NOT NULL, dependencies TEXT NOT NULL, package_ref TEXT NOT NULL,
                    claim_token TEXT, lease_until REAL, claim_generation INTEGER NOT NULL DEFAULT 0,
                    package_generation INTEGER NOT NULL DEFAULT 1,
                    result TEXT, accepted_by TEXT, accepted_at REAL, acceptance_decision TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )""")
                db.execute("""CREATE TABLE IF NOT EXISTS recovery_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT NOT NULL,
                    recovered_by TEXT NOT NULL,
                    recovered_at REAL NOT NULL,
                    prior_status TEXT NOT NULL,
                    recovery_mode TEXT NOT NULL,
                    reason TEXT NOT NULL
                )""")
                db.execute("""CREATE TABLE IF NOT EXISTS workflow_events (
                    event_seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id TEXT NOT NULL UNIQUE,
                    task_id TEXT,
                    package_generation INTEGER NOT NULL,
                    kind TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    payload TEXT NOT NULL
                )""")
                db.execute("""CREATE TABLE IF NOT EXISTS workflow_handoffs (
                    handoff_id TEXT PRIMARY KEY,
                    event_id TEXT NOT NULL,
                    task_id TEXT,
                    package_generation INTEGER NOT NULL,
                    scope_version TEXT,
                    recipient TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    state TEXT NOT NULL,
                    reserved_by TEXT,
                    reserved_at REAL,
                    recorded_at REAL,
                    receipt TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )""")
                db.execute("""CREATE TABLE IF NOT EXISTS workflow_board_bindings (
                    role TEXT NOT NULL,
                    thread_id TEXT NOT NULL,
                    task_ids TEXT NOT NULL,
                    bound_by TEXT NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY(role,thread_id)
                )""")
                db.execute("""CREATE TABLE IF NOT EXISTS workflow_task_proposals (
                    proposal_id TEXT PRIMARY KEY,
                    proposer TEXT NOT NULL,
                    proposal_type TEXT NOT NULL,
                    priority TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    status TEXT NOT NULL,
                    decision TEXT,
                    decided_by TEXT,
                    decided_at REAL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )""")
                db.execute("""CREATE TRIGGER IF NOT EXISTS workflow_events_no_update
                              BEFORE UPDATE ON workflow_events BEGIN
                              SELECT RAISE(ABORT,'workflow_events is append-only'); END""")
                db.execute("""CREATE TRIGGER IF NOT EXISTS workflow_events_no_delete
                              BEFORE DELETE ON workflow_events BEGIN
                              SELECT RAISE(ABORT,'workflow_events is append-only'); END""")
                # Additive migrations preserve historical task payloads and decisions.
                db.execute("BEGIN IMMEDIATE")
                columns = {row["name"] for row in db.execute("PRAGMA table_info(tasks)")}
                if "acceptance_decision" not in columns:
                    db.execute("ALTER TABLE tasks ADD COLUMN acceptance_decision TEXT")
                if "package_generation" not in columns:
                    db.execute("ALTER TABLE tasks ADD COLUMN package_generation INTEGER NOT NULL DEFAULT 1")
                handoff_columns = {row["name"] for row in db.execute("PRAGMA table_info(workflow_handoffs)")}
                if "scope_version" not in handoff_columns:
                    db.execute("ALTER TABLE workflow_handoffs ADD COLUMN scope_version TEXT")
                db.commit()
        except sqlite3.Error as exc:
            raise StorageError(str(exc)) from exc

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(str(self.path), timeout=30, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout=30000")
        return db

    def _tx(self):
        db = self._connect()
        db.execute("BEGIN IMMEDIATE")
        return db

    @staticmethod
    def _append_event(db: sqlite3.Connection, task_id: str, generation: int,
                      kind: str, actor: str, payload: dict[str, Any], now: float) -> str:
        event_id = uuid.uuid4().hex
        db.execute("""INSERT INTO workflow_events(event_id,task_id,package_generation,kind,actor,created_at,payload)
                      VALUES(?,?,?,?,?,?,?)""",
                   (event_id, task_id, generation, kind, actor, now, canonical(payload)))
        return event_id

    @staticmethod
    def _latest_event_id(db: sqlite3.Connection, task_id: str, kind: str) -> str | None:
        row = db.execute("SELECT event_id FROM workflow_events WHERE task_id=? AND kind=? ORDER BY event_seq DESC LIMIT 1",
                          (task_id, kind)).fetchone()
        return row["event_id"] if row else None

    @staticmethod
    def _execution_decision(db: sqlite3.Connection, task_id: str) -> tuple[bool, dict[str, Any] | None]:
        row = db.execute("""SELECT event_seq,event_id,package_generation,actor,payload FROM workflow_events
                            WHERE task_id=? AND kind='execution_authorization'
                            ORDER BY event_seq DESC LIMIT 1""", (task_id,)).fetchone()
        if row is None:
            # Existing and legacy packages keep their established authorization.
            return True, None
        try:
            payload = json.loads(row["payload"])
        except (ValueError, TypeError, RecursionError):
            raise ContractError("Invalid execution authorization record") from None
        if not isinstance(payload, dict) or payload.get("decision") not in ("pause", "resume", "cancel"):
            raise ContractError("Invalid execution authorization record")
        return payload.get("decision") == "resume", {
            "event_seq": row["event_seq"], "event_id": row["event_id"],
            "package_generation": row["package_generation"], "actor": row["actor"], **payload,
        }

    @staticmethod
    def _authorization_result(db: sqlite3.Connection, row: sqlite3.Row, operation: str,
                              actor: str | None, token: str | None, now: float) -> dict[str, Any]:
        if operation not in ("claim", "start", "write", "checkpoint", "report", "block"):
            raise ContractError("operation must be claim, start, write, checkpoint, report or block")
        authorized, decision = Workflow._execution_decision(db, row["task_id"])
        result = {"task_id": row["task_id"], "scope_version": row["scope_version"],
                  "package_generation": row["package_generation"], "operation": operation,
                  "authorized": authorized, "decision": decision.get("decision", "default_authorized") if decision else "default_authorized",
                  "decision_event_id": decision.get("event_id") if decision else None,
                  "allowed": False, "reason": "execution_paused" if not authorized else "operation_not_allowed"}
        if operation == "claim":
            if not authorized:
                return result
            if row["status"] != "submitted":
                return {**result, "reason": "task_not_submitted"}
            if actor != row["worker"]:
                return {**result, "reason": "assigned_worker_mismatch"}
            if not Workflow._dependencies_accepted(db, row):
                return {**result, "reason": "dependencies_not_accepted"}
            return {**result, "allowed": True, "reason": "allowed"}
        if operation == "start":
            if not authorized:
                return result
            allowed = row["status"] == "claimed" and actor == row["worker"] \
                and token is not None and row["claim_token"] == token \
                and row["lease_until"] is not None and row["lease_until"] > now
            return {**result, "allowed": allowed,
                    "reason": "allowed" if allowed else "claim_mismatch_or_expired"}
        if operation in ("write", "checkpoint", "report", "block"):
            token_ok = actor == row["worker"] and token is not None and row["claim_token"] == token \
                and row["lease_until"] is not None and row["lease_until"] > now \
                and row["status"] in ("claimed", "running")
            if not token_ok:
                return {**result, "reason": "claim_mismatch_or_expired"}
            if authorized:
                return {**result, "allowed": row["status"] == "running",
                        "reason": "allowed" if row["status"] == "running" else "task_not_running"}
            if operation in ("checkpoint", "report", "block"):
                return {**result, "allowed": row["status"] == "running",
                        "reason": "preserve_started_work" if row["status"] == "running" else "task_not_running"}
            return result
        return result

    def execution_authorization(self, task_id: str, scope_version: str, package_generation: int,
                                actor: str, claim_token: str | None = None,
                                operation: str = "write", *,
                                db: sqlite3.Connection | None = None) -> dict[str, Any]:
        """Check exact task authority; pass an open write transaction to avoid TOCTOU."""
        scope_version = self._required_text(scope_version, "scope_version", 200)
        actor = self._required_text(actor, "actor", 200)
        if type(package_generation) is not int or package_generation < 1:
            raise ContractError("package_generation must be a positive integer")
        if claim_token is not None and (not isinstance(claim_token, str) or not claim_token):
            raise ContractError("claim_token must be non-empty when supplied")
        def check(connection: sqlite3.Connection) -> dict[str, Any]:
            row = connection.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if row is None:
                raise ContractError("unknown task_id")
            if row["scope_version"] != scope_version or row["package_generation"] != package_generation:
                return {"task_id": task_id, "scope_version": row["scope_version"],
                        "package_generation": row["package_generation"], "operation": operation,
                        "authorized": False, "allowed": False, "reason": "stale_scope_or_generation",
                        "decision": None, "decision_event_id": None}
            return self._authorization_result(connection, row, operation, actor, claim_token, time.time())
        if db is not None:
            return check(db)
        with closing(self._connect()) as connection:
            return check(connection)

    @staticmethod
    def _entry_path(value: Any, label: str) -> str:
        if not isinstance(value, str) or not value or "\\" in value or "\x00" in value:
            raise ContractError(f"{label} must be a canonical relative path")
        path = PurePosixPath(value)
        if path.is_absolute() or not path.parts or path.as_posix() != value or ":" in path.parts[0] \
                or any(part in ("", ".", "..") for part in path.parts):
            raise ContractError(f"{label} must be a canonical relative path")
        return value

    @staticmethod
    def _reject_reparse(path: Path, *, allow_missing_leaf: bool = False) -> Path:
        absolute = path.absolute()
        current = Path(absolute.anchor)
        parts = absolute.parts[1:] if absolute.anchor else absolute.parts
        for index, part in enumerate(parts):
            current = current / part
            try:
                info = os.lstat(current)
            except FileNotFoundError:
                if allow_missing_leaf and index == len(parts) - 1:
                    break
                raise ContractError("artifact path component is missing") from None
            if os.path.islink(current) or (getattr(info, "st_file_attributes", 0) & 0x400):
                raise ContractError("artifact reparse point refused")
            if index < len(parts) - 1 and not stat.S_ISDIR(info.st_mode):
                raise ContractError("artifact parent is not a directory")
            if index == len(parts) - 1 and stat.S_ISREG(info.st_mode) and info.st_nlink != 1:
                raise ContractError("artifact hard link refused")
        return absolute

    @classmethod
    def _clean_entry_requirements(cls, value: Any) -> list[dict[str, str]]:
        if not isinstance(value, list) or not 1 <= len(value) <= 20:
            raise ContractError("requirements must contain 1 to 20 entries")
        clean = []
        seen = set()
        for item in value:
            if not isinstance(item, dict) or set(item) != {"evidence_type", "artifact_path"}:
                raise ContractError("each requirement needs evidence_type and artifact_path")
            evidence_type = cls._required_text(item["evidence_type"], "evidence_type", 120)
            artifact_path = cls._entry_path(item["artifact_path"], "artifact_path")
            key = (evidence_type, artifact_path)
            if key in seen:
                raise ContractError("requirements must be unique")
            seen.add(key)
            clean.append({"evidence_type": evidence_type, "artifact_path": artifact_path})
        return clean

    def set_entry_requirements(self, task_id: str, actor: str, scope_version: str,
                               package_generation: int, requirements: Any) -> dict[str, Any]:
        clean = self._clean_entry_requirements(requirements)
        if type(package_generation) is not int or package_generation < 1:
            raise ContractError("package_generation must be a positive integer")
        db = self._tx()
        now = time.time()
        try:
            row = db.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if row is None:
                raise ContractError("unknown task_id")
            if row["acceptor"] != actor:
                raise ContractError("only the named acceptor may set entry requirements")
            if row["scope_version"] != scope_version or row["package_generation"] != package_generation:
                raise WorkflowError("entry requirements are stale for current scope or generation")
            if row["status"] not in ("submitted", "claimed", "running"):
                raise WorkflowError("entry requirements must be set before report")
            prior = db.execute("""SELECT event_id FROM workflow_events WHERE task_id=?
                                  AND package_generation=? AND kind='entry_requirements' LIMIT 1""",
                               (task_id, package_generation)).fetchone()
            if prior:
                raise WorkflowError("entry requirements are immutable once declared")
            inherited = db.execute("""SELECT payload FROM workflow_events WHERE task_id=?
                                      AND package_generation=? AND kind='entry_requirements_required'
                                      ORDER BY event_seq DESC LIMIT 1""",
                                   (task_id, package_generation)).fetchone()
            if inherited and clean != json.loads(inherited["payload"]).get("requirements"):
                raise WorkflowError("revised generation must retain inherited entry requirements")
            prior_action = db.execute("""SELECT 1 FROM workflow_events WHERE task_id=?
                                        AND package_generation=? AND kind IN ('artifact_write','result') LIMIT 1""",
                                      (task_id, package_generation)).fetchone()
            if prior_action:
                raise WorkflowError("entry requirements must precede controlled writes and report")
            event_id = self._append_event(db, task_id, package_generation, "entry_requirements", actor,
                                          {"scope_version": scope_version, "requirements": clean}, now)
            db.commit()
            return {"task_id": task_id, "scope_version": scope_version,
                    "package_generation": package_generation, "requirements": clean, "event_id": event_id}
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def write_artifact(self, task_id: str, actor: str, token: str, scope_version: str,
                       package_generation: int, artifact_path: str, content: str,
                       *, allowed_paths: set[str] | None = None) -> dict[str, Any]:
        """Atomically authorize and create one bounded file while holding the workflow write transaction."""
        with self._artifact_transaction() as (db, rollback):
            return self._write_artifact(db, rollback, task_id, actor, token, scope_version,
                                        package_generation, artifact_path, content, allowed_paths=allowed_paths)

    @contextmanager
    def _artifact_transaction(self):
        # Keep compensation live through the result handoff and the SQLite commit.
        with closing(self._tx()) as db, ExitStack() as rollback:
            yield db, rollback
            db.commit()
            rollback.pop_all()

    @staticmethod
    def _remove_created_artifact(target: Path, created: os.stat_result) -> None:
        try:
            if os.path.samestat(created, target.lstat()):
                target.unlink()
        except FileNotFoundError:
            pass

    def _write_artifact(self, db: sqlite3.Connection, rollback: ExitStack, task_id: str,
                        actor: str, token: str, scope_version: str, package_generation: int,
                        artifact_path: str, content: str, *,
                        allowed_paths: set[str] | None = None) -> dict[str, Any]:
        relative = self._entry_path(artifact_path, "artifact_path")
        data = content.encode("utf-8") if isinstance(content, str) else None
        if data is None or len(data) > 1_048_576:
            raise ContractError("artifact content must be text of at most 1 MiB")
        row = db.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        if row is None:
            raise ContractError("unknown task_id")
        if row["scope_version"] != scope_version or row["package_generation"] != package_generation:
            raise WorkflowError("artifact write is stale for current scope or generation")
        owned = self._owned(db, task_id, actor, token, time.time())
        authorization = self._authorization_result(db, owned, "write", actor, token, time.time())
        if not authorization["allowed"]:
            raise WorkflowError(authorization["reason"])
        payload = _json(row["payload"], "task payload")
        spec = payload.get("package_spec") or {}
        bounds = spec.get("write_bounds", []) if isinstance(spec, dict) else []
        normalized_bounds = [self._entry_path(bound, "write_bound") for bound in bounds
                             if isinstance(bound, str) and bound.strip()]
        if not any(relative == bound or relative.startswith(bound.rstrip("/") + "/")
                   for bound in normalized_bounds):
            raise ContractError("artifact is outside package write_bounds")
        if allowed_paths is not None and relative not in allowed_paths:
            raise ContractError("artifact is outside controlled execution allowlist")
        root = self._reject_reparse(Path(row["artifact_root"])).resolve(strict=True)
        target = root.joinpath(*PurePosixPath(relative).parts)
        self._reject_reparse(target, allow_missing_leaf=True)
        target.parent.resolve(strict=True).relative_to(root)
        if target.exists():
            raise ContractError("artifact overwrite refused")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        descriptor = os.open(target, flags, 0o600)
        try:
            rollback.callback(self._remove_created_artifact, target, os.fstat(descriptor))
            with os.fdopen(descriptor, "wb", closefd=False) as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
        finally:
            os.close(descriptor)
        digest = hashlib.sha256(data).hexdigest()
        event_id = self._append_event(db, task_id, package_generation, "artifact_write", actor,
                                      {"scope_version": scope_version, "path": relative,
                                       "size": len(data), "sha256": digest}, time.time())
        return {"task_id": task_id, "path": relative, "size": len(data),
                "sha256": digest, "event_id": event_id}

    def original_entry_readback(self, task_id: str, actor: str, scope_version: str,
                                package_generation: int, evidence_type: str,
                                artifact_path: str) -> dict[str, Any]:
        relative = self._entry_path(artifact_path, "artifact_path")
        evidence_type = self._required_text(evidence_type, "evidence_type", 120)
        db = self._tx()
        try:
            row = db.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if row is None:
                raise ContractError("unknown task_id")
            if row["acceptor"] != actor:
                raise ContractError("only the named acceptor may read back original-entry evidence")
            if row["scope_version"] != scope_version or row["package_generation"] != package_generation:
                raise WorkflowError("readback is stale for current scope or generation")
            if row["status"] != "result":
                raise WorkflowError("original-entry readback requires a recorded result")
            requirement_event = db.execute("""SELECT payload FROM workflow_events WHERE task_id=?
                AND package_generation=? AND kind='entry_requirements' ORDER BY event_seq DESC LIMIT 1""",
                (task_id, package_generation)).fetchone()
            if not requirement_event:
                raise WorkflowError("owner entry requirements are not configured")
            requirements = json.loads(requirement_event["payload"]).get("requirements", [])
            if not any(item.get("evidence_type") == evidence_type and item.get("artifact_path") == relative
                       for item in requirements if isinstance(item, dict)):
                raise WorkflowError("readback does not match an owner requirement")
            result = json.loads(row["result"] or "{}")
            root = self._reject_reparse(Path(row["artifact_root"])).resolve(strict=True)
            path = self._reject_reparse(root.joinpath(*PurePosixPath(relative).parts)).resolve(strict=True)
            path.relative_to(root)
            artifact = next((item for item in result.get("artifacts", [])
                             if Path(item.get("path", "")).resolve(strict=True) == path), None)
            if artifact is None:
                raise WorkflowError("readback must cover an artifact in the recorded result")
            data = path.read_bytes()
            if len(data) > 1_048_576:
                raise ContractError("readback artifact exceeds 1 MiB")
            digest = hashlib.sha256(data).hexdigest()
            if digest != artifact.get("sha256") or len(data) != artifact.get("size"):
                raise WorkflowError("recorded result artifact has changed")
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ContractError("original-entry readback requires UTF-8 text") from exc
            event_id = self._append_event(db, task_id, package_generation, "original_entry_readback", actor,
                                          {"scope_version": scope_version, "evidence_type": evidence_type,
                                           "artifact_path": relative, "sha256": digest, "size": len(data)}, time.time())
            db.commit()
            return {"task_id": task_id, "scope_version": scope_version,
                    "package_generation": package_generation, "evidence_type": evidence_type,
                    "artifact_path": relative, "sha256": digest, "size": len(data),
                    "event_id": event_id, "content": text}
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def _verify_entry_requirements(self, db: sqlite3.Connection, row: sqlite3.Row) -> None:
        task_id, generation = row["task_id"], row["package_generation"]
        configured = db.execute("""SELECT payload FROM workflow_events WHERE task_id=?
                                  AND package_generation=? AND kind='entry_requirements'
                                  ORDER BY event_seq DESC LIMIT 1""", (task_id, generation)).fetchone()
        inherited = db.execute("""SELECT payload FROM workflow_events WHERE task_id=?
                                 AND package_generation=? AND kind='entry_requirements_required'
                                 ORDER BY event_seq DESC LIMIT 1""", (task_id, generation)).fetchone()
        if configured is None and inherited is None:
            return
        if configured is None:
            raise WorkflowError("owner must redeclare inherited entry requirements for this generation")
        config = json.loads(configured["payload"])
        requirements = config.get("requirements")
        if config.get("scope_version") != row["scope_version"]:
            raise WorkflowError("entry requirements are stale for current scope")
        if inherited is not None and requirements != json.loads(inherited["payload"]).get("requirements"):
            raise WorkflowError("entry requirements cannot be removed or weakened after revision")
        result = json.loads(row["result"] or "{}")
        refs = result.get("entry_evidence")
        if refs is not None:
            if not isinstance(refs, list) or any(not isinstance(item, dict) or set(item) != {"event_id"}
                                                 or not isinstance(item["event_id"], str) or not item["event_id"]
                                                 for item in refs):
                raise WorkflowError("entry_evidence must contain event_id references only")
            ref_ids = [item["event_id"] for item in refs]
            if len(set(ref_ids)) != len(ref_ids):
                raise WorkflowError("entry_evidence references must be unique")
        else:
            ref_ids = None
        events = db.execute("""SELECT event_id,actor,payload FROM workflow_events WHERE task_id=?
                               AND package_generation=? AND kind='original_entry_readback' ORDER BY event_seq""",
                            (task_id, generation)).fetchall()
        root = self._reject_reparse(Path(row["artifact_root"])).resolve(strict=True)
        evidence = []
        for event in events:
            if event["actor"] != row["acceptor"] or (ref_ids is not None and event["event_id"] not in ref_ids):
                continue
            item = json.loads(event["payload"])
            if item.get("scope_version") != row["scope_version"]:
                continue
            relative = item.get("artifact_path")
            if not isinstance(relative, str):
                continue
            path = root
            try:
                path = self._reject_reparse(root.joinpath(*PurePosixPath(relative).parts)).resolve(strict=True)
                path.relative_to(root)
                data = path.read_bytes()
            except (OSError, ValueError, RuntimeError):
                continue
            digest = hashlib.sha256(data).hexdigest()
            if digest != item.get("sha256") or len(data) != item.get("size"):
                continue
            artifact = next((a for a in result.get("artifacts", [])
                             if Path(a.get("path", "")).resolve(strict=False) == path), None)
            if artifact is None or artifact.get("sha256") != digest or artifact.get("size") != len(data):
                continue
            evidence.append((event["event_id"], item.get("evidence_type"), relative))
        for requirement in requirements:
            if not any(item[1] == requirement["evidence_type"] and item[2] == requirement["artifact_path"]
                       for item in evidence):
                raise WorkflowError("required original-entry evidence is missing or stale")
        if ref_ids is not None:
            valid_ids = {item[0] for item in evidence}
            if set(ref_ids) != valid_ids or len(ref_ids) != len(requirements):
                raise WorkflowError("entry_evidence references do not exactly satisfy owner requirements")

    def set_execution_authorization(self, task_id: str, actor: str, decision: str,
                                    scope_version: str, package_generation: int,
                                    reason: str) -> dict[str, Any]:
        actor = self._required_text(actor, "actor", 200)
        scope_version = self._required_text(scope_version, "scope_version", 200)
        reason = self._required_text(reason, "reason")
        if decision not in ("pause", "resume"):
            raise ContractError("decision must be pause or resume")
        if type(package_generation) is not int or package_generation < 1:
            raise ContractError("package_generation must be a positive integer")
        db = self._tx(); now = time.time()
        try:
            row = db.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if row is None:
                raise ContractError("unknown task_id")
            if row["acceptor"] != actor:
                raise ContractError("only the named acceptor may change execution authorization")
            if row["scope_version"] != scope_version or row["package_generation"] != package_generation:
                raise WorkflowError("authorization decision is stale for current scope or generation")
            current, prior = self._execution_decision(db, task_id)
            if current == (decision == "resume"):
                db.commit()
                return {"task_id": task_id, "scope_version": scope_version,
                        "package_generation": package_generation, "decision": decision,
                        "authorized": current, "idempotent": True,
                        "event_id": prior.get("event_id") if prior else None, "handoff": None}
            event_id = self._append_event(db, task_id, package_generation, "execution_authorization", actor,
                                          {"decision": decision, "scope_version": scope_version,
                                           "reason": reason}, now)
            db.execute("""UPDATE workflow_handoffs SET state='superseded',recorded_at=?,updated_at=?
                          WHERE task_id=? AND kind='ready' AND state='pending'""", (now, now, task_id))
            handoff = None
            if decision == "resume" and row["status"] == "submitted" and self._dependencies_accepted(db, row):
                handoff = self._ready_handoff(db, row, event_id, now)
            db.execute("UPDATE tasks SET updated_at=? WHERE task_id=?", (now, task_id))
            db.commit()
            return {"task_id": task_id, "scope_version": scope_version,
                    "package_generation": package_generation, "decision": decision,
                    "authorized": decision == "resume", "idempotent": False,
                    "event_id": event_id, "handoff": handoff}
        except Exception:
            db.rollback(); raise
        finally:
            db.close()

    def _checkpoint_snapshot(self, db: sqlite3.Connection, task_id: str, package_generation: int) -> dict[str, Any] | None:
        rows = db.execute("""SELECT event_id,kind,payload FROM workflow_events WHERE task_id=?
                             AND package_generation=? AND kind IN ('progress','checkpoint')
                             ORDER BY event_seq DESC LIMIT 5""", (task_id, package_generation)).fetchall()
        if not rows:
            return None
        checkpoints = []
        for event in rows:
            payload = json.loads(event["payload"])
            item = {"event_id": event["event_id"], "kind": event["kind"],
                    "action": payload.get("action"), "evidence": payload.get("evidence"),
                    "next_action": payload.get("next_action"),
                    "artifacts": payload.get("artifacts", [])[:20]}
            checkpoints.append(item)
        return {"latest": checkpoints[0], "recent": checkpoints}

    def checkpoint(self, task_id: str, actor: str, token: str, scope_version: str,
                   package_generation: int, action: str, evidence: str,
                   next_action: str, artifacts: list[dict[str, Any]]) -> dict[str, Any]:
        action = self._required_text(action, "action")
        evidence = self._required_text(evidence, "evidence")
        next_action = self._required_text(next_action, "next_action")
        if not isinstance(artifacts, list) or len(artifacts) > 20:
            raise ContractError("artifacts must be a list of at most 20 existing file references")
        if any(not isinstance(item, dict) or set(item) != {"path"} for item in artifacts):
            raise ContractError("each checkpoint artifact must contain only a relative path")
        db = self._tx(); now = time.time()
        try:
            row = db.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if row is None:
                raise ContractError("unknown task_id")
            if row["scope_version"] != scope_version or row["package_generation"] != package_generation:
                raise WorkflowError("checkpoint is stale for current scope or generation")
            auth = self._authorization_result(db, row, "checkpoint", actor, token, now)
            if not auth["allowed"]:
                raise WorkflowError(auth["reason"])
            normalized = self._result_value(row["artifact_root"], {"artifacts": artifacts})["artifacts"]
            event_id = self._append_event(db, task_id, package_generation, "checkpoint", actor,
                                          {"action": action, "evidence": evidence,
                                           "next_action": next_action, "artifacts": normalized}, now)
            db.execute("UPDATE tasks SET updated_at=? WHERE task_id=?", (now, task_id))
            db.commit()
            return {"task_id": task_id, "status": row["status"], "event_id": event_id,
                    "checkpoint": {"action": action, "evidence": evidence,
                                   "next_action": next_action, "artifacts": normalized},
                    "idempotent": False}
        except Exception:
            db.rollback(); raise
        finally:
            db.close()

    def execution_checkpoint(self, task_id: str, scope_version: str,
                             package_generation: int) -> dict[str, Any]:
        with closing(self._connect()) as db:
            row = db.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if row is None:
                raise ContractError("unknown task_id")
            if row["scope_version"] != scope_version or row["package_generation"] != package_generation:
                raise WorkflowError("checkpoint read is stale for current scope or generation")
            snapshot = self._checkpoint_snapshot(db, task_id, package_generation)
            return {"task_id": task_id, "scope_version": scope_version,
                    "package_generation": package_generation, "checkpoint": snapshot}

    def _ready_dependents(self, db: sqlite3.Connection, accepted_task_id: str, now: float) -> list[dict[str, Any]]:
        ready: list[dict[str, Any]] = []
        rows = db.execute("SELECT * FROM tasks WHERE status='submitted' ORDER BY created_at,task_id").fetchall()
        for row in rows:
            if accepted_task_id not in json.loads(row["dependencies"]):
                continue
            if self._dependencies_accepted(db, row):
                event_id = self._append_event(db, row["task_id"], row["package_generation"],
                                              "dependency_ready", row["acceptor"],
                                              {"accepted_dependency": accepted_task_id}, now)
                handoff = self._ready_handoff(db, row, event_id, now)
                if handoff:
                    ready.append(handoff)
        return ready

    @staticmethod
    def _create_handoff(db: sqlite3.Connection, *, event_id: str, task_id: str | None, generation: int,
                        recipient: str, kind: str, payload: dict[str, Any], now: float,
                        scope_version: str | None = None,
                        handoff_id: str | None = None) -> dict[str, Any]:
        handoff_id = handoff_id or f"{event_id}:{kind}:{task_id}"
        db.execute("""INSERT INTO workflow_handoffs(handoff_id,event_id,task_id,package_generation,
                      scope_version,recipient,kind,payload,state,created_at,updated_at)
                      VALUES(?,?,?,?,?,?,?,?,'pending',?,?)""",
                   (handoff_id, event_id, task_id, generation, scope_version, recipient, kind, canonical(payload), now, now))
        return {"handoff_id": handoff_id, "event_id": event_id, "task_id": task_id,
                "generation": generation, "scope_version": scope_version,
                "recipient": recipient, "kind": kind, "payload": payload,
                "state": "pending", "created_at": now, "updated_at": now, "receipt": None}

    @staticmethod
    def _package_handoff_payload(row: sqlite3.Row) -> dict[str, Any]:
        payload = json.loads(row["payload"])
        return {"task_id": row["task_id"], "generation": row["package_generation"],
                "scope_version": row["scope_version"], "package_ref": row["package_ref"],
                "worker": row["worker"], "acceptor": row["acceptor"],
                "dependencies": json.loads(row["dependencies"]),
                "package_spec": payload.get("package_spec")}

    @staticmethod
    def _ready_handoff(db: sqlite3.Connection, row: sqlite3.Row, event_id: str, now: float) -> dict[str, Any]:
        authorized, _ = Workflow._execution_decision(db, row["task_id"])
        if not authorized:
            return {}
        message = Workflow._package_handoff_payload(row)
        if message["package_spec"] is None:
            return {}
        return Workflow._create_handoff(db, event_id=event_id, task_id=row["task_id"],
                                        generation=row["package_generation"], recipient=row["worker"],
                                        kind="ready", payload=message, now=now,
                                        scope_version=row["scope_version"])

    @staticmethod
    def _package_spec(value: Any) -> dict[str, Any]:
        if not isinstance(value, dict) or set(value) != Workflow.PACKAGE_SPEC_KEYS:
            raise ContractError("package_spec must contain exactly goal, inputs, acceptance, write_bounds, next_action")
        for field in ("goal", "next_action"):
            item = value[field]
            if not isinstance(item, str) or not item.strip() or len(item) > 4000:
                raise ContractError(f"package_spec.{field} must be a non-empty string of at most 4000 characters")
        for field in ("inputs", "acceptance", "write_bounds"):
            items = value[field]
            if not isinstance(items, list) or len(items) > 200:
                raise ContractError(f"package_spec.{field} must be a list with at most 200 strings")
            if field == "acceptance" and not items:
                raise ContractError("package_spec.acceptance must contain at least one criterion")
            if any(not isinstance(item, str) or not item.strip() or len(item) > 4000 for item in items):
                raise ContractError(f"package_spec.{field} items must be non-empty strings of at most 4000 characters")
        return {**value, "inputs": list(value["inputs"]), "acceptance": list(value["acceptance"]),
                "write_bounds": list(value["write_bounds"])}

    @staticmethod
    def same_identity(left: str, right: str) -> bool:
        """Compare Windows SID spellings for separation of duties, never to grant access."""
        if left == right:
            return True
        def sid(value):
            match = re.fullmatch(r"(?:win:)?s-1-([0-9]+(?:-[0-9]+)+)", value.strip(), re.I | re.ASCII)
            if match:
                return tuple(part.lstrip("0") or "0" for part in match[1].split("-"))
        key = sid(left)
        return key is not None and key == sid(right)

    @staticmethod
    def _payload(payload: dict[str, Any], *, allow_package_spec: bool = False) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ContractError("task contract must be a JSON object")
        if "package_spec" in payload and not allow_package_spec:
            raise ContractError("structured packages must use submit_package with the named acceptor")
        missing = Workflow.REQUIRED - payload.keys()
        if missing:
            raise ContractError("missing fields: " + ", ".join(sorted(missing)))
        for key in ("task_id", "scope_version", "worker", "acceptor", "artifact_root", "package_ref"):
            if not isinstance(payload[key], str) or not payload[key].strip():
                raise ContractError(f"{key} must be a non-empty string")
        if Workflow.same_identity(payload["worker"], payload["acceptor"]):
            raise ContractError("worker and acceptor must be distinct identities")
        deps = payload["dependencies"]
        if not isinstance(deps, list) or any(not isinstance(x, str) or not x for x in deps):
            raise ContractError("dependencies must be a list of task_id strings")
        if len(set(deps)) != len(deps) or payload["task_id"] in deps:
            raise ContractError("dependencies must be unique and cannot include this task")
        root = Path(payload["artifact_root"]).expanduser().resolve()
        if not root.exists() or not root.is_dir():
            raise ContractError("artifact_root must already exist as a directory")
        normalized = dict(payload)
        normalized["artifact_root"] = str(root)
        normalized["dependencies"] = sorted(deps)
        if allow_package_spec:
            if "package_spec" not in payload:
                raise ContractError("package_spec is required for submit_package")
            normalized["package_spec"] = Workflow._package_spec(payload["package_spec"])
        return normalized

    def submit(self, payload: dict[str, Any]) -> dict[str, Any]:
        p = self._payload(payload)
        encoded = canonical(p)
        now = time.time()
        db = self._tx()
        try:
            existing = db.execute("SELECT payload,status FROM tasks WHERE task_id=?", (p["task_id"],)).fetchone()
            if existing:
                if existing["payload"] != encoded:
                    raise ContractError("task_id already exists with a different payload")
                event_id = self._latest_event_id(db, p["task_id"], "submitted_legacy")
                db.commit()
                return {"task_id": p["task_id"], "status": existing["status"],
                        "idempotent": True, "event_id": event_id}
            for dep in p["dependencies"]:
                if not db.execute("SELECT 1 FROM tasks WHERE task_id=?", (dep,)).fetchone():
                    raise ContractError(f"unknown dependency: {dep}")
            db.execute("""INSERT INTO tasks(task_id,payload,status,worker,acceptor,scope_version,
                artifact_root,dependencies,package_ref,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (p["task_id"], encoded, "submitted", p["worker"], p["acceptor"], p["scope_version"],
                 p["artifact_root"], canonical(p["dependencies"]), p["package_ref"], now, now))
            event_id = self._append_event(db, p["task_id"], 1, "submitted_legacy", "legacy_submitter_unknown",
                                          {"scope_version": p["scope_version"]}, now)
            db.commit()
            return {"task_id": p["task_id"], "status": "submitted", "idempotent": False, "event_id": event_id}
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def submit_package(self, payload: dict[str, Any], actor: str) -> dict[str, Any]:
        p = self._payload(payload, allow_package_spec=True)
        if not isinstance(actor, str) or not actor.strip() or actor != p["acceptor"]:
            raise ContractError("submit_package requires the named acceptor as explicit owner confirmation")
        encoded = canonical(p)
        now = time.time()
        db = self._tx()
        try:
            existing = db.execute("SELECT payload,status,package_generation FROM tasks WHERE task_id=?",
                                  (p["task_id"],)).fetchone()
            if existing:
                if existing["payload"] != encoded:
                    raise ContractError("task_id already exists with a different payload")
                event_id = self._latest_event_id(db, p["task_id"], "submitted")
                handoff = db.execute("SELECT * FROM workflow_handoffs WHERE task_id=? AND kind='ready' ORDER BY created_at DESC LIMIT 1",
                                     (p["task_id"],)).fetchone()
                db.commit()
                return {"task_id": p["task_id"], "status": existing["status"], "generation": existing["package_generation"],
                        "idempotent": True, "event_id": event_id,
                        "handoff": self._handoff_dict(handoff) if handoff else None}
            for dep in p["dependencies"]:
                if not db.execute("SELECT 1 FROM tasks WHERE task_id=?", (dep,)).fetchone():
                    raise ContractError(f"unknown dependency: {dep}")
            db.execute("""INSERT INTO tasks(task_id,payload,status,worker,acceptor,scope_version,
                artifact_root,dependencies,package_ref,package_generation,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,1,?,?)""",
                (p["task_id"], encoded, "submitted", p["worker"], p["acceptor"], p["scope_version"],
                 p["artifact_root"], canonical(p["dependencies"]), p["package_ref"], now, now))
            row = db.execute("SELECT * FROM tasks WHERE task_id=?", (p["task_id"],)).fetchone()
            event_id = self._append_event(db, p["task_id"], 1, "submitted", actor,
                                          {"scope_version": p["scope_version"], "package_spec": p["package_spec"]}, now)
            handoff = self._ready_handoff(db, row, event_id, now) if self._dependencies_accepted(db, row) else None
            db.commit()
            return {"task_id": p["task_id"], "status": "submitted", "generation": 1,
                    "idempotent": False, "event_id": event_id, "handoff": handoff}
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def propose_package(self, payload: dict[str, Any], proposer: str,
                        proposal_type: str = "feature", priority: str = "normal",
                        proposal_id: str | None = None) -> dict[str, Any]:
        """Record a role-discovered task without bypassing owner confirmation.

        Proposals are deliberately separate from executable tasks.  A role may
        report a feature, bug, optimization, or follow-up, but only the named
        acceptor can promote it through ``promote_proposal`` into the normal
        submitted state.
        """
        if not isinstance(proposer, str) or not proposer.strip():
            raise ContractError("proposer is required")
        if proposal_type not in self.PROPOSAL_TYPES:
            raise ContractError("proposal_type must be feature, bug, optimization or followup")
        if priority not in self.PROPOSAL_PRIORITIES:
            raise ContractError("priority must be low, normal, high or urgent")
        if proposal_id is None:
            proposal_id = "proposal:" + uuid.uuid4().hex
        if not isinstance(proposal_id, str) or not proposal_id.strip() or len(proposal_id) > 300:
            raise ContractError("proposal_id must be a non-empty string")
        p = self._payload(payload, allow_package_spec=True)
        encoded = canonical(p)
        now = time.time()
        db = self._tx()
        try:
            existing = db.execute("SELECT * FROM workflow_task_proposals WHERE proposal_id=?",
                                 (proposal_id,)).fetchone()
            if existing:
                if (existing["payload"], existing["proposer"], existing["proposal_type"], existing["priority"]) != \
                   (encoded, proposer, proposal_type, priority):
                    raise ContractError("proposal_id already exists with different content")
                db.commit()
                return {"proposal_id": proposal_id, "status": existing["status"], "idempotent": True,
                        "decision": existing["decision"]}
            db.execute("""INSERT INTO workflow_task_proposals(
                proposal_id,proposer,proposal_type,priority,payload,status,created_at,updated_at)
                VALUES(?,?,?,?,?,'proposed',?,?)""",
                       (proposal_id, proposer.strip(), proposal_type, priority, encoded, now, now))
            event_id = self._append_event(db, "", 0, "proposal_submitted", proposer.strip(),
                                          {"proposal_id": proposal_id, "proposal_type": proposal_type,
                                           "priority": priority, "task_id": p["task_id"],
                                           "acceptor": p["acceptor"]}, now)
            db.commit()
            return {"proposal_id": proposal_id, "status": "proposed", "idempotent": False,
                    "event_id": event_id, "task_id": p["task_id"], "acceptor": p["acceptor"]}
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def promote_proposal(self, proposal_id: str, actor: str) -> dict[str, Any]:
        """Promote a proposal only after the named acceptor explicitly confirms it."""
        if not isinstance(proposal_id, str) or not proposal_id.strip():
            raise ContractError("proposal_id is required")
        if not isinstance(actor, str) or not actor.strip():
            raise ContractError("actor is required")
        db = self._tx()
        now = time.time()
        try:
            proposal = db.execute("SELECT * FROM workflow_task_proposals WHERE proposal_id=?",
                                  (proposal_id,)).fetchone()
            if proposal is None:
                raise ContractError("unknown proposal_id")
            payload = json.loads(proposal["payload"])
            p = self._payload(payload, allow_package_spec=True)
            if actor != p["acceptor"]:
                raise ContractError("only the named acceptor may promote a proposal")
            if proposal["status"] == "promoted":
                row = db.execute("SELECT * FROM tasks WHERE task_id=?", (p["task_id"],)).fetchone()
                db.commit()
                return {"proposal_id": proposal_id, "task_id": p["task_id"],
                        "status": row["status"] if row else "submitted", "idempotent": True}
            if proposal["status"] != "proposed":
                raise WorkflowError(f"cannot promote proposal from status {proposal['status']}")
            existing = db.execute("SELECT task_id FROM tasks WHERE task_id=?", (p["task_id"],)).fetchone()
            if existing:
                raise ContractError("task_id already exists; proposal remains proposed")
            for dep in p["dependencies"]:
                if not db.execute("SELECT 1 FROM tasks WHERE task_id=?", (dep,)).fetchone():
                    raise ContractError(f"unknown dependency: {dep}")
            db.execute("""INSERT INTO tasks(task_id,payload,status,worker,acceptor,scope_version,
                artifact_root,dependencies,package_ref,package_generation,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,1,?,?)""",
                       (p["task_id"], canonical(p), "submitted", p["worker"], p["acceptor"],
                        p["scope_version"], p["artifact_root"], canonical(p["dependencies"]),
                        p["package_ref"], now, now))
            row = db.execute("SELECT * FROM tasks WHERE task_id=?", (p["task_id"],)).fetchone()
            submitted_event = self._append_event(db, p["task_id"], 1, "submitted", actor,
                                                 {"scope_version": p["scope_version"],
                                                  "package_spec": p["package_spec"],
                                                  "source_proposal_id": proposal_id}, now)
            handoff = self._ready_handoff(db, row, submitted_event, now) if self._dependencies_accepted(db, row) else None
            decision = canonical({"decision": "promote", "task_id": p["task_id"],
                                  "source_proposal_id": proposal_id})
            db.execute("""UPDATE workflow_task_proposals SET status='promoted',decision=?,
                        decided_by=?,decided_at=?,updated_at=? WHERE proposal_id=?""",
                       (decision, actor, now, now, proposal_id))
            event_id = self._append_event(db, "", 0, "proposal_promoted", actor,
                                          {"proposal_id": proposal_id, "task_id": p["task_id"]}, now)
            db.commit()
            return {"proposal_id": proposal_id, "task_id": p["task_id"], "status": "submitted",
                    "idempotent": False, "event_id": event_id, "handoff": handoff}
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def reject_proposal(self, proposal_id: str, actor: str, reason: str) -> dict[str, Any]:
        if not isinstance(proposal_id, str) or not proposal_id.strip():
            raise ContractError("proposal_id is required")
        if not isinstance(actor, str) or not actor.strip() or not isinstance(reason, str) or not reason.strip():
            raise ContractError("actor and reason are required")
        db = self._tx(); now = time.time()
        try:
            proposal = db.execute("SELECT * FROM workflow_task_proposals WHERE proposal_id=?", (proposal_id,)).fetchone()
            if proposal is None:
                raise ContractError("unknown proposal_id")
            payload = json.loads(proposal["payload"])
            if actor != payload["acceptor"]:
                raise ContractError("only the named acceptor may reject a proposal")
            if proposal["status"] == "rejected":
                db.commit()
                return {"proposal_id": proposal_id, "status": "rejected", "idempotent": True}
            if proposal["status"] != "proposed":
                raise WorkflowError(f"cannot reject proposal from status {proposal['status']}")
            decision = canonical({"decision": "reject", "reason": reason.strip()})
            db.execute("""UPDATE workflow_task_proposals SET status='rejected',decision=?,
                        decided_by=?,decided_at=?,updated_at=? WHERE proposal_id=?""",
                       (decision, actor, now, now, proposal_id))
            event_id = self._append_event(db, "", 0, "proposal_rejected", actor,
                                          {"proposal_id": proposal_id, "reason": reason.strip()}, now)
            db.commit()
            return {"proposal_id": proposal_id, "status": "rejected", "idempotent": False,
                    "event_id": event_id}
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def list_proposals(self, status: str = "pending", limit: int = 100) -> list[dict[str, Any]]:
        if status not in ("pending", "proposed", "promoted", "rejected", "all"):
            raise ContractError("invalid proposal status")
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ContractError("limit must be 1..500")
        query = "SELECT * FROM workflow_task_proposals"
        args: tuple[Any, ...] = ()
        if status == "pending":
            query += " WHERE status='proposed'"
        elif status != "all":
            query += " WHERE status=?"; args = (status,)
        query += " ORDER BY updated_at DESC,proposal_id LIMIT ?"; args = (*args, limit)
        with closing(self._connect()) as db:
            out = []
            for row in db.execute(query, args).fetchall():
                payload = json.loads(row["payload"]); spec = payload.get("package_spec", {})
                out.append({"proposal_id": row["proposal_id"], "status": row["status"],
                            "proposer": row["proposer"], "proposal_type": row["proposal_type"],
                            "priority": row["priority"], "task_id": payload.get("task_id"),
                            "worker": payload.get("worker"), "acceptor": payload.get("acceptor"),
                            "goal": spec.get("goal"), "next_action": spec.get("next_action"),
                            "decision": json.loads(row["decision"]) if row["decision"] else None,
                            "created_at": row["created_at"], "updated_at": row["updated_at"]})
            return out

    def _expire(self, db: sqlite3.Connection, row: sqlite3.Row, now: float) -> sqlite3.Row:
        if row["status"] in ("claimed", "running") and row["lease_until"] is not None and row["lease_until"] <= now:
            db.execute("UPDATE tasks SET status='recovery_required',claim_token=NULL,updated_at=? WHERE task_id=?",
                       (now, row["task_id"]))
            self._append_event(db, row["task_id"], row["package_generation"], "lease_expired", "workflow_runtime",
                               {"prior_status": row["status"], "lease_until": row["lease_until"]}, now)
            return db.execute("SELECT * FROM tasks WHERE task_id=?", (row["task_id"],)).fetchone()
        return row

    @staticmethod
    def _dependencies_accepted(db: sqlite3.Connection, row: sqlite3.Row) -> bool:
        deps = json.loads(row["dependencies"])
        return all((d := db.execute("SELECT status FROM tasks WHERE task_id=?", (dep,)).fetchone()) and d["status"] == "accepted" for dep in deps)

    def claim(self, actor: str, lease_seconds: int = 900, task_id: str | None = None) -> dict[str, Any]:
        if not actor or lease_seconds < 1 or lease_seconds > 86400:
            raise ContractError("actor is required and lease_seconds must be 1..86400")
        if task_id is not None and (not isinstance(task_id, str) or not task_id.strip()):
            raise ContractError("task_id must be a non-empty string when supplied")
        db = self._tx()
        now = time.time()
        try:
            # Expired claims are quarantined, never silently returned to the ready queue.
            rows = db.execute("SELECT * FROM tasks WHERE status IN ('claimed','running') AND lease_until<=?", (now,)).fetchall()
            for row in rows:
                self._expire(db, row, now)
            rows = db.execute("SELECT * FROM tasks WHERE status='submitted' ORDER BY created_at,task_id").fetchall()
            row = next((r for r in rows if r["worker"] == actor
                        and (task_id is None or r["task_id"] == task_id)
                        and self._authorization_result(db, r, "claim", actor, None, now)["allowed"]
                        and self._dependencies_accepted(db, r)), None)
            if row is None:
                db.commit()
                return {"claimed": False, "reason": "no_ready_task_for_worker" if task_id is None
                        else "no_ready_task_for_worker_and_task_id", **({"task_id": task_id} if task_id is not None else {})}
            token, until, event_id = self._record_claim(db, row, actor, lease_seconds, now)
            db.commit()
            return {"claimed": True, "task_id": row["task_id"], "scope_version": row["scope_version"],
                    "claim_token": token, "lease_until": until, "generation": row["claim_generation"] + 1,
                    "package_generation": row["package_generation"], "event_id": event_id,
                    "resume_checkpoint": self._checkpoint_snapshot(db, row["task_id"], row["package_generation"])}
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def _record_claim(self, db: sqlite3.Connection, row: sqlite3.Row, actor: str,
                      lease_seconds: int, now: float) -> tuple[str, float, str]:
        token = secrets.token_urlsafe(32)
        until = now + lease_seconds
        db.execute("UPDATE tasks SET status='claimed',claim_token=?,lease_until=?,claim_generation=claim_generation+1,updated_at=? WHERE task_id=?",
                   (token, until, now, row["task_id"]))
        event_id = self._append_event(db, row["task_id"], row["package_generation"], "claimed", actor,
                                      {"claim_generation": row["claim_generation"] + 1, "lease_until": until}, now)
        return token, until, event_id

    def _owned(self, db: sqlite3.Connection, task_id: str, actor: str, token: str, now: float) -> sqlite3.Row:
        row = db.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        if row is None:
            raise ContractError("unknown task_id")
        row = self._expire(db, row, now)
        if row["worker"] != actor:
            raise ContractError("only the assigned worker may use this operation")
        if not token or row["claim_token"] != token or row["lease_until"] is None or row["lease_until"] <= now:
            raise WorkflowError("claim token is invalid, expired, or superseded")
        return row

    def start(self, task_id: str, actor: str, token: str) -> dict[str, Any]:
        with closing(self._tx()) as db, db:
            return self._start(db, task_id, actor, token)

    def _start(self, db: sqlite3.Connection, task_id: str, actor: str, token: str) -> dict[str, Any]:
        now = time.time()
        row = self._owned(db, task_id, actor, token, now)
        auth = self._authorization_result(db, row, "start", actor, token, now)
        if not auth["allowed"]:
            raise WorkflowError(auth["reason"])
        if row["status"] == "running":
            event_id = self._latest_event_id(db, task_id, "started")
            return {"task_id": task_id, "status": "running", "idempotent": True, "event_id": event_id}
        if row["status"] != "claimed":
            raise WorkflowError(f"cannot start from status {row['status']}")
        db.execute("UPDATE tasks SET status='running',updated_at=? WHERE task_id=?", (now, task_id))
        event_id = self._append_event(db, task_id, row["package_generation"], "started", actor, {}, now)
        return {"task_id": task_id, "status": "running", "idempotent": False, "event_id": event_id}

    @staticmethod
    def _required_text(value: Any, label: str, limit: int = 4000) -> str:
        if not isinstance(value, str) or not value.strip() or len(value) > limit:
            raise ContractError(f"{label} must be a non-empty string of at most {limit} characters")
        return value.strip()

    def progress(self, task_id: str, actor: str, token: str, action: str,
                 evidence: str, next_action: str) -> dict[str, Any]:
        action = self._required_text(action, "action")
        evidence = self._required_text(evidence, "evidence")
        next_action = self._required_text(next_action, "next_action")
        db = self._tx()
        now = time.time()
        try:
            row = self._owned(db, task_id, actor, token, now)
            auth = self._authorization_result(db, row, "write", actor, token, now)
            if not auth["allowed"]:
                raise WorkflowError(auth["reason"])
            if row["status"] != "running":
                raise WorkflowError("progress requires a running package")
            event_id = self._append_event(db, task_id, row["package_generation"], "progress", actor,
                                          {"action": action, "evidence": evidence,
                                           "next_action": next_action}, now)
            db.execute("UPDATE tasks SET updated_at=? WHERE task_id=?", (now, task_id))
            db.commit()
            return {"task_id": task_id, "status": "running", "event_id": event_id,
                    "updated_at": now, "idempotent": False}
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def block_unstarted_handoff(self, handoff_id: str, actor: str, confirm_no_inflight: bool,
                               blocker: str, evidence: str, next_action: str) -> dict[str, Any]:
        """Named-owner disposition for a completed delivery with no worker action.

        Never requeues the old unknown or invents a worker claim. A real owner
        must analyze the resulting blocked task before any scope revision.
        """
        if confirm_no_inflight is not True:
            raise ContractError("unstarted disposition requires confirmed no in-flight worker")
        blocker = self._required_text(blocker, "blocker")
        evidence = self._required_text(evidence, "evidence")
        next_action = self._required_text(next_action, "next_action")
        db = self._tx(); now = time.time()
        try:
            h = db.execute("SELECT * FROM workflow_handoffs WHERE handoff_id=?", (handoff_id,)).fetchone()
            if h is None or h['kind'] != 'ready' or h['state'] != 'unknown':
                raise WorkflowError("requires an unknown ready handoff")
            row = db.execute("SELECT * FROM tasks WHERE task_id=?", (h['task_id'],)).fetchone()
            if row is None or row['acceptor'] != actor:
                raise ContractError("only the named acceptor may dispose an unstarted handoff")
            if (row['status'] != 'submitted' or row['claim_token'] is not None
                    or row['package_generation'] != h['package_generation']
                    or row['scope_version'] != h['scope_version']):
                raise WorkflowError("task is claimed, changed or no longer unstarted")
            receipt = json.loads(h['receipt'] or '{}')
            if (receipt.get('turn_completed') is not True or receipt.get('status') != 'completed'
                    or receipt.get('execution_confirmed') is not False
                    or receipt.get('first_callback') or receipt.get('callback_event_ids')
                    or receipt.get('tool_calls')):
                raise WorkflowError("receipt does not prove a completed turn without callbacks")
            actions = db.execute("""SELECT COUNT(*) FROM workflow_events WHERE task_id=?
                AND package_generation=? AND kind IN ('claimed','started','progress','result','blocked')""",
                (row['task_id'],row['package_generation'])).fetchone()[0]
            if actions:
                raise WorkflowError("recorded worker actions prevent unstarted disposition")
            payload={'blocker':blocker,'evidence':evidence,'last_valid_action':None,
                     'next_action':next_action,'source_handoff_id':handoff_id,
                     'owner_disposition':'completed_without_worker_action'}
            db.execute("UPDATE tasks SET status='blocked',updated_at=? WHERE task_id=?",(now,row['task_id']))
            event_id=self._append_event(db,row['task_id'],row['package_generation'],'blocked',actor,payload,now)
            message=self._package_handoff_payload(row);message.update(payload)
            handoff=self._create_handoff(db,event_id=event_id,task_id=row['task_id'],
                generation=row['package_generation'],scope_version=row['scope_version'],
                recipient=actor,kind='blocked',payload=message,now=now)
            db.commit()
            return {'task_id':row['task_id'],'status':'blocked','event_id':event_id,'handoff':handoff,
                    'original_handoff_preserved':True}
        except Exception:
            db.rollback();raise
        finally:
            db.close()

    def block(self, task_id: str, actor: str, token: str, blocker: str, evidence: str,
              last_valid_action: str | None, next_action: str) -> dict[str, Any]:
        blocker = self._required_text(blocker, "blocker")
        evidence = self._required_text(evidence, "evidence")
        next_action = self._required_text(next_action, "next_action")
        if last_valid_action is not None:
            last_valid_action = self._required_text(last_valid_action, "last_valid_action")
        db = self._tx()
        now = time.time()
        try:
            row = self._owned(db, task_id, actor, token, now)
            auth = self._authorization_result(db, row, "block", actor, token, now)
            if not auth["allowed"]:
                raise WorkflowError(auth["reason"])
            if row["status"] != "running":
                raise WorkflowError("blocking requires a running package")
            event_payload = {"blocker": blocker, "evidence": evidence,
                             "last_valid_action": last_valid_action, "next_action": next_action}
            db.execute("UPDATE tasks SET status='blocked',claim_token=NULL,lease_until=NULL,updated_at=? WHERE task_id=?",
                       (now, task_id))
            event_id = self._append_event(db, task_id, row["package_generation"], "blocked", actor,
                                          event_payload, now)
            message = self._package_handoff_payload(row)
            message.update(event_payload)
            handoff = self._create_handoff(db, event_id=event_id, task_id=task_id,
                                           generation=row["package_generation"], scope_version=row["scope_version"],
                                           recipient=row["acceptor"], kind="blocked",
                                           payload=message, now=now)
            db.commit()
            return {"task_id": task_id, "status": "blocked", "event_id": event_id, "handoff": handoff}
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def analyze_blocked(self, task_id: str, actor: str, analysis: str, evidence: str,
                        disposition: str, next_action: str) -> dict[str, Any]:
        analysis = self._required_text(analysis, "analysis")
        evidence = self._required_text(evidence, "evidence")
        next_action = self._required_text(next_action, "next_action")
        if disposition not in ("revise", "wait"):
            raise ContractError("disposition must be revise or wait")
        db = self._tx()
        now = time.time()
        try:
            row = db.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if row is None:
                raise ContractError("unknown task_id")
            if row["acceptor"] != actor:
                raise ContractError("only the named acceptor may analyze a blocked package")
            if row["status"] != "blocked":
                raise WorkflowError("analysis requires a blocked package")
            event_id = self._append_event(db, task_id, row["package_generation"], "owner_analysis", actor,
                                          {"analysis": analysis, "evidence": evidence,
                                           "disposition": disposition, "next_action": next_action}, now)
            db.execute("UPDATE tasks SET updated_at=? WHERE task_id=?", (now, task_id))
            db.commit()
            return {"task_id": task_id, "status": "blocked", "event_id": event_id,
                    "disposition": disposition, "next_action": next_action}
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def revise(self, task_id: str, actor: str, scope_version: str,
               package_spec: dict[str, Any], *, revision_guard=None) -> dict[str, Any]:
        scope_version = self._required_text(scope_version, "scope_version", 200)
        spec = self._package_spec(package_spec)
        db = self._tx()
        now = time.time()
        try:
            row = db.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if row is None:
                raise ContractError("unknown task_id")
            if row["acceptor"] != actor:
                raise ContractError("only the named acceptor may revise this package")
            if row["status"] != "blocked":
                raise WorkflowError("revision requires a blocked package")
            if revision_guard is not None:
                revision_guard(db, row, now)
            analysis = db.execute("""SELECT payload FROM workflow_events WHERE task_id=? AND package_generation=?
                                     AND kind='owner_analysis' ORDER BY event_seq DESC LIMIT 1""",
                                  (task_id, row["package_generation"])).fetchone()
            if not analysis:
                raise WorkflowError("owner analysis with evidence is required before revision")
            analysis_payload = json.loads(analysis["payload"])
            if analysis_payload.get("disposition") != "revise":
                raise WorkflowError("latest owner analysis does not authorize revision")
            if scope_version == row["scope_version"]:
                raise ContractError("revised scope_version must differ from the current version")
            payload = json.loads(row["payload"])
            payload["scope_version"] = scope_version
            payload["package_spec"] = spec
            generation = row["package_generation"] + 1
            prior_requirements = db.execute("""SELECT payload FROM workflow_events WHERE task_id=?
                                               AND package_generation=? AND kind IN
                                               ('entry_requirements','entry_requirements_required')
                                               ORDER BY event_seq DESC LIMIT 1""",
                                            (task_id, row["package_generation"])).fetchone()
            inherited = json.loads(prior_requirements["payload"]).get("requirements") if prior_requirements else None
            db.execute("""UPDATE tasks SET payload=?,scope_version=?,package_generation=?,status='submitted',
                          claim_token=NULL,lease_until=NULL,result=NULL,accepted_by=NULL,accepted_at=NULL,
                          acceptance_decision=NULL,updated_at=? WHERE task_id=?""",
                       (canonical(payload), scope_version, generation, now, task_id))
            event_id = self._append_event(db, task_id, generation, "revised", actor,
                                          {"prior_generation": row["package_generation"],
                                           "prior_scope_version": row["scope_version"],
                                           "scope_version": scope_version, "package_spec": spec,
                                           "analysis_event_id": self._latest_event_id(db, task_id, "owner_analysis")}, now)
            if inherited:
                self._append_event(db, task_id, generation, "entry_requirements_required", actor,
                                   {"scope_version": scope_version, "requirements": inherited,
                                    "prior_generation": row["package_generation"]}, now)
            current = db.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            handoff = self._ready_handoff(db, current, event_id, now) if self._dependencies_accepted(db, current) else None
            db.commit()
            return {"task_id": task_id, "status": "submitted", "scope_version": scope_version,
                    "generation": generation, "event_id": event_id, "handoff": handoff,
                    "idempotent": False}
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def _result_value(self, root: str, result: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(result, dict) or not isinstance(result.get("artifacts", []), list):
            raise ContractError("result must be an object with an artifacts list")
        artifacts = []
        base = Path(root).resolve()
        for item in result.get("artifacts", []):
            rel = item.get("path") if isinstance(item, dict) else None
            if not isinstance(rel, str) or not rel:
                raise ContractError("each artifact requires a relative path")
            path = (base / rel).resolve()
            try:
                path.relative_to(base)
            except ValueError as exc:
                raise ContractError(f"artifact escapes authorized root: {rel}") from exc
            if not path.is_file():
                raise ContractError(f"artifact is missing or not a file: {rel}")
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            artifacts.append({"path": str(path), "sha256": digest, "size": path.stat().st_size})
        clean = {k: v for k, v in result.items() if k != "artifacts"}
        return {**clean, "artifacts": artifacts}

    def result(self, task_id: str, actor: str, token: str, value: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(value, dict):
            raise ContractError("result must be a JSON object")
        with closing(self._tx()) as db, db:
            return self._record_result(db, task_id, actor, token, value)

    def _record_result(self, db: sqlite3.Connection, task_id: str, actor: str, token: str,
                       value: dict[str, Any]) -> dict[str, Any]:
        now = time.time()
        row = db.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        if row is None:
            raise ContractError("unknown task_id")
        if row["status"] == "result":
            if row["worker"] != actor:
                raise ContractError("only the assigned worker may retry a result")
            if row["claim_token"] != token:
                raise WorkflowError("claim token is invalid or superseded")
        else:
            row = self._owned(db, task_id, actor, token, now)
            if row["status"] != "running":
                raise WorkflowError(f"cannot submit result from status {row['status']}")
            auth = self._authorization_result(db, row, "report", actor, token, now)
            if not auth["allowed"]:
                raise WorkflowError(auth["reason"])
        if value.get("scope_version") != row["scope_version"]:
            raise ContractError("result scope_version does not match the claimed package version")
        clean = self._result_value(row["artifact_root"], value)
        encoded = canonical(clean)
        # Same-token retry is idempotent only for byte-equivalent normalized result.
        if row["status"] == "result":
            if row["result"] == encoded:
                event_id = self._latest_event_id(db, task_id, "result")
                return {"task_id": task_id, "status": "result", "idempotent": True,
                        "result": clean, "event_id": event_id, "handoff": None}
            raise ContractError("a different result is already recorded")
        db.execute("UPDATE tasks SET status='result',result=?,updated_at=? WHERE task_id=?", (encoded, now, task_id))
        event_id = self._append_event(db, task_id, row["package_generation"], "result", actor,
                                      {"scope_version": row["scope_version"], "result": clean}, now)
        message = self._package_handoff_payload(row)
        message["result"] = clean
        handoff = self._create_handoff(db, event_id=event_id, task_id=task_id,
                                       generation=row["package_generation"], scope_version=row["scope_version"],
                                       recipient=row["acceptor"], kind="result",
                                       payload=message, now=now)
        return {"task_id": task_id, "status": "result", "idempotent": False,
                "result": clean, "event_id": event_id, "handoff": handoff}

    def submit_local_text(self, task_id: str, actor: str, scope_version: str, package_generation: int,
                          artifact_path: str, content: str, *,
                          submission_guard: Callable[[sqlite3.Connection, sqlite3.Row], bool | None]) -> dict[str, Any]:
        """Trusted desktop only. The declared role is not an authenticated worker identity.

        The caller must check its project, original package and explicit opt-in on the locked row,
        raising or returning False on refusal. The claim stays internal and acceptance remains separate.
        """
        if not callable(submission_guard):
            raise ContractError("a local submission guard is required")
        if not isinstance(task_id, str) or not task_id.strip():
            raise ContractError("task_id must be a non-empty string")
        if type(package_generation) is not int or package_generation < 1:
            raise ContractError("package_generation must be a positive integer")
        if not isinstance(content, str) or not content.strip():
            raise ContractError("local artifact content must be non-empty text")
        with self._artifact_transaction() as (db, rollback):
            row = db.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if row is None:
                raise ContractError("unknown task_id")
            if submission_guard(db, row) is False:
                raise WorkflowError("local submission guard refused")
            if not db.in_transaction:
                raise WorkflowError("local submission guard ended the transaction")
            if row["scope_version"] != scope_version or row["package_generation"] != package_generation:
                raise WorkflowError("local submission is stale for current scope or generation")
            if actor != row["worker"] or self.same_identity(actor, row["acceptor"]):
                raise ContractError("local submission requires a worker distinct from the acceptor")
            now = time.time()
            auth = self._authorization_result(db, row, "claim", actor, None, now)
            if not auth["allowed"]:
                raise WorkflowError(auth["reason"])
            token, _, _ = self._record_claim(db, row, actor, 900, now)
            self._start(db, task_id, actor, token)
            written = self._write_artifact(db, rollback, task_id, actor, token, scope_version,
                                           package_generation, artifact_path, content)
            receipt = self._record_result(db, task_id, actor, token, {
                "scope_version": scope_version, "submission_mode": "local_role",
                "summary": "本机角色提交文本（身份自报）", "artifacts": [{"path": artifact_path}],
            })
            recorded = receipt["result"]["artifacts"][0]
            if recorded["sha256"] != written["sha256"] or recorded["size"] != written["size"]:
                raise WorkflowError("artifact changed during local submission")
            return receipt

    def accept(self, task_id: str, actor: str, decision: str, *, review_guard=None, criterion_checks=None) -> dict[str, Any]:
        if not isinstance(decision, str) or not decision.strip():
            raise ContractError("acceptance decision/reason is required")
        db = self._tx()
        now = time.time()
        try:
            row = db.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if row is None:
                raise ContractError("unknown task_id")
            if row["acceptor"] != actor:
                raise ContractError("only the named acceptor may accept")
            if row["status"] == "result" and self.same_identity(row["worker"], actor):
                raise ContractError("worker and acceptor must be distinct identities")
            if review_guard is not None:
                review_guard(db, row)
            if row["status"] == "accepted":
                prior = row["acceptance_decision"]
                if prior is None:
                    raise WorkflowError("acceptance decision is unknown for this legacy accepted task; refusing to infer it")
                if prior != decision:
                    raise ContractError("task is already accepted with a different decision")
                db.commit()
                return {"task_id": task_id, "status": "accepted", "idempotent": True,
                        "decision": prior, "decision_status": "recorded",
                        "event_id": self._latest_event_id(db, task_id, "accepted"), "ready_handoffs": []}
            if row["status"] != "result":
                raise WorkflowError("acceptance requires a recorded result")
            self._verify_entry_requirements(db, row)
            db.execute("UPDATE tasks SET status='accepted',accepted_by=?,accepted_at=?,acceptance_decision=?,updated_at=? WHERE task_id=?",
                       (actor, now, decision, now, task_id))
            receipt = {"decision": decision, "result": json.loads(row["result"] or "{}")}
            if criterion_checks is not None:
                receipt["criterion_checks"] = criterion_checks
            event_id = self._append_event(db, task_id, row["package_generation"], "accepted", actor, receipt, now)
            ready = self._ready_dependents(db, task_id, now)
            db.commit()
            return {"task_id": task_id, "status": "accepted", "idempotent": False,
                    "decision": decision, "decision_status": "recorded", "event_id": event_id,
                    "ready_handoffs": ready}
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def reject_result(self, task_id: str, actor: str, reason: str, evidence: str,
                      next_action: str, *, review_guard=None) -> dict[str, Any]:
        reason = self._required_text(reason, "reason")
        evidence = self._required_text(evidence, "evidence")
        next_action = self._required_text(next_action, "next_action")
        db = self._tx()
        now = time.time()
        try:
            row = db.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if row is None:
                raise ContractError("unknown task_id")
            if row["acceptor"] != actor:
                raise ContractError("only the named acceptor may reject this result")
            if review_guard is not None:
                review_guard(db, row)
            if row["status"] != "result":
                raise WorkflowError("result rejection requires a recorded result")
            result_event_id = self._latest_event_id(db, task_id, "result")
            payload = {"reason": reason, "evidence": evidence, "next_action": next_action,
                       "result_event_id": result_event_id}
            db.execute("UPDATE tasks SET status='blocked',claim_token=NULL,lease_until=NULL,updated_at=? WHERE task_id=?",
                       (now, task_id))
            event_id = self._append_event(db, task_id, row["package_generation"], "result_rejected", actor,
                                          payload, now)
            message = self._package_handoff_payload(row)
            message.update(payload)
            handoff = self._create_handoff(db, event_id=event_id, task_id=task_id,
                                           generation=row["package_generation"], scope_version=row["scope_version"],
                                           recipient=row["acceptor"], kind="blocked", payload=message, now=now)
            db.commit()
            return {"task_id": task_id, "status": "blocked", "event_id": event_id,
                    "result_event_id": result_event_id, "handoff": handoff}
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def recover(self, task_id: str, actor: str, confirm_no_inflight: bool,
                revoke_active: bool = False, reason: str | None = None) -> dict[str, Any]:
        if type(confirm_no_inflight) is not bool or not confirm_no_inflight:
            raise ContractError("recovery requires explicit confirmation that no worker remains in flight")
        if type(revoke_active) is not bool:
            raise ContractError("revoke_active must be a boolean")
        if reason is not None and (not isinstance(reason, str) or not reason.strip()):
            raise ContractError("recovery reason must be non-empty when supplied")
        if revoke_active and reason is None:
            raise ContractError("active claim revocation requires a reason")
        if not revoke_active and reason is not None:
            raise ContractError("reason is only accepted for explicit active claim revocation")
        db = self._tx()
        now = time.time()
        try:
            row = db.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if row is None:
                raise ContractError("unknown task_id")
            row = self._expire(db, row, now)
            if row["acceptor"] != actor:
                raise ContractError("only the named acceptor/owner may take the task back")
            if revoke_active:
                if row["status"] not in ("claimed", "running") or row["lease_until"] is None or row["lease_until"] <= now:
                    raise WorkflowError("active revocation requires a non-expired claimed or running task")
                recovery_mode = "active_revocation"
                recovery_reason = reason.strip()
            else:
                if row["status"] != "recovery_required":
                    raise WorkflowError("task is not expired and awaiting owner recovery")
                recovery_mode = "expired_recovery"
                recovery_reason = "lease_expired"
            prior_status = row["status"]
            db.execute("""INSERT INTO recovery_events(task_id,recovered_by,recovered_at,prior_status,recovery_mode,reason)
                          VALUES(?,?,?,?,?,?)""",
                       (task_id, actor, now, prior_status, recovery_mode, recovery_reason))
            db.execute("UPDATE tasks SET status='submitted',claim_token=NULL,lease_until=NULL,updated_at=? WHERE task_id=?", (now, task_id))
            event_id = self._append_event(db, task_id, row["package_generation"], "recovered", actor,
                                          {"prior_status": prior_status, "recovery_mode": recovery_mode,
                                           "reason": recovery_reason}, now)
            handoff = self._ready_handoff(db, db.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone(),
                                          event_id, now) if self._dependencies_accepted(db, row) else None
            db.commit()
            return {"task_id": task_id, "status": "submitted", "recovered_by": actor,
                    "recovery_mode": recovery_mode, "recovery_reason": recovery_reason,
                    "prior_status": prior_status, "ready": self._is_ready(task_id),
                    "event_id": event_id, "handoff": handoff}
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def _is_ready(self, task_id: str) -> bool:
        with closing(self._connect()) as db:
            row = db.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            authorized, _ = self._execution_decision(db, task_id)
            return bool(row and authorized and row["status"] == "submitted" and self._dependencies_accepted(db, row))

    def list_tasks(self, view: str = "pending") -> list[dict[str, Any]]:
        if view not in ("pending", "ready"):
            raise ContractError("view must be pending or ready")
        now = time.time()
        with closing(self._connect()) as db:
            rows = db.execute("SELECT * FROM tasks ORDER BY created_at,task_id").fetchall()
            out = []
            for row in rows:
                status = row["status"]
                expired = status in ("claimed", "running") and row["lease_until"] is not None and row["lease_until"] <= now
                authorized, _ = self._execution_decision(db, row["task_id"])
                ready = authorized and status == "submitted" and self._dependencies_accepted(db, row)
                include = (status not in ("accepted",)) if view == "pending" else ready
                if include:
                    out.append({"task_id": row["task_id"], "status": "recovery_required" if expired else status,
                                "scope_version": row["scope_version"], "worker": row["worker"],
                                "acceptor": row["acceptor"], "dependencies": json.loads(row["dependencies"]),
                                "ready": ready, "lease_expired": expired})
            return out

    @staticmethod
    def _handoff_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {"handoff_id": row["handoff_id"], "event_id": row["event_id"],
                "task_id": row["task_id"], "generation": row["package_generation"],
                "scope_version": row["scope_version"], "recipient": row["recipient"],
                "kind": row["kind"], "payload": json.loads(row["payload"]),
                "state": row["state"], "created_at": row["created_at"],
                "updated_at": row["updated_at"],
                "receipt": json.loads(row["receipt"]) if row["receipt"] else None}

    def recent_board_handoffs(self, *, recipient: str, state: str, limit: int,
                              matches: Callable[[dict[str, Any]], bool]) -> list[dict[str, Any]]:
        """Apply the adapter's scope predicate before counting rows. No queue mutation."""
        if not isinstance(recipient, str) or not recipient.strip() or state not in ("all", "pending"):
            raise ContractError("invalid board handoff query")
        if type(limit) is not int or not 1 <= limit <= 500 or not callable(matches):
            raise ContractError("invalid board handoff filter")
        # Do not change FIFO order for dispatchers. A recipient can host several
        # roles, and a role can have several historical sets of allowed tasks.
        sql = """SELECT * FROM workflow_handoffs
                 WHERE kind='board_sync' AND recipient=?"""
        if state == "pending":
            sql += " AND state='pending'"
        sql += " ORDER BY updated_at DESC, created_at DESC, rowid DESC"
        result = []
        with closing(self._connect()) as db:
            for raw in db.execute(sql, (recipient,)):
                row = self._handoff_dict(raw)
                if matches(row):
                    result.append(row)
                    if len(result) == limit:
                        break
        return result

    def list_handoffs(self, state: str = "pending", recipient: str | None = None,
                      kind: str | None = None, limit: int = 100,
                      task_ids: list[str] | None = None, current_only: bool = False) -> list[dict[str, Any]]:
        if state not in ("pending", "sending", "queued", "submitted", "unknown", "failed", "superseded", "all"):
            raise ContractError("invalid handoff state")
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ContractError("limit must be 1..500")
        if type(current_only) is not bool:
            raise ContractError("current_only must be a boolean")
        if task_ids is not None and (not isinstance(task_ids, list) or len(task_ids) > 200
                                     or any(not isinstance(item, str) or not item.strip() for item in task_ids)
                                     or len(task_ids) != len(set(task_ids))):
            raise ContractError("task_ids must be a unique list of non-empty task IDs")
        if task_ids == []:
            return []
        query = "SELECT * FROM workflow_handoffs WHERE 1=1"
        args: list[Any] = []
        if current_only:
            # Filter before LIMIT: obsolete scope rows must not starve the
            # current owner's result when the consumer batch size is one.
            query += """ AND (kind='board_sync' OR EXISTS (SELECT 1 FROM tasks AS current_task
                WHERE current_task.task_id=workflow_handoffs.task_id
                  AND current_task.package_generation=workflow_handoffs.package_generation
                  AND current_task.scope_version=workflow_handoffs.scope_version
                  AND ((kind='ready' AND current_task.status='submitted')
                    OR (kind='result' AND current_task.status='result')
                    OR (kind='blocked' AND current_task.status='blocked'))))"""
        if state != "all":
            query += " AND state=?"; args.append(state)
        if recipient is not None:
            query += " AND recipient=?"; args.append(recipient)
        if kind is not None:
            if kind not in ("ready", "blocked", "result", "board_sync"):
                raise ContractError("invalid handoff kind")
            query += " AND kind=?"; args.append(kind)
        if task_ids is not None:
            placeholders = ",".join("?" for _ in task_ids)
            query += f" AND (task_id IN ({placeholders}) OR kind='board_sync')"
            args.extend(task_ids)
        query += " ORDER BY created_at,handoff_id LIMIT ?"; args.append(limit)
        with closing(self._connect()) as db:
            rows = db.execute(query, args).fetchall()
            out = []
            allowed = set(task_ids) if task_ids is not None else None
            for row in rows:
                if row["kind"] == "board_sync" and allowed is not None:
                    refs = json.loads(row["payload"]).get("task_refs", [])
                    ref_ids = {ref.get("task_id") for ref in refs if isinstance(ref, dict)}
                    if not ref_ids or not ref_ids.issubset(allowed):
                        continue
                out.append(self._handoff_dict(row))
            return out

    @staticmethod
    def _handoff_is_current(db: sqlite3.Connection, handoff: sqlite3.Row) -> bool:
        if handoff["kind"] == "board_sync":
            return False
        row = db.execute("SELECT * FROM tasks WHERE task_id=?", (handoff["task_id"],)).fetchone()
        if row is None or row["package_generation"] != handoff["package_generation"] \
                or row["scope_version"] != handoff["scope_version"]:
            return False
        if handoff["kind"] == "ready":
            authorized, decision = Workflow._execution_decision(db, row["task_id"])
            event = db.execute("SELECT event_seq FROM workflow_events WHERE event_id=?", (handoff["event_id"],)).fetchone()
            if not authorized or (decision and event and event["event_seq"] < decision["event_seq"]):
                return False
            return row["status"] == "submitted" and row["worker"] == handoff["recipient"] \
                and Workflow._dependencies_accepted(db, row)
        if handoff["kind"] == "blocked":
            return row["status"] == "blocked" and row["acceptor"] == handoff["recipient"]
        if handoff["kind"] == "result":
            return row["status"] == "result" and row["acceptor"] == handoff["recipient"]
        return False

    def reserve_handoff(self, handoff_id: str, dispatcher: str) -> dict[str, Any]:
        dispatcher = self._required_text(dispatcher, "dispatcher", 200)
        db = self._tx()
        now = time.time()
        try:
            handoff = db.execute("SELECT * FROM workflow_handoffs WHERE handoff_id=?", (handoff_id,)).fetchone()
            if handoff is None:
                raise ContractError("unknown handoff_id")
            if handoff["kind"] == "board_sync":
                raise WorkflowError("board_sync handoffs cannot be reserved by the workflow dispatcher")
            if handoff["state"] != "pending":
                db.commit()
                return {"reserved": False, "reason": "handoff_not_pending", "state": handoff["state"]}
            if not self._handoff_is_current(db, handoff):
                db.execute("UPDATE workflow_handoffs SET state='superseded',recorded_at=?,updated_at=? WHERE handoff_id=?",
                           (now, now, handoff_id))
                task_id = handoff["task_id"]
                current = db.execute("SELECT package_generation FROM tasks WHERE task_id=?", (task_id,)).fetchone()
                self._append_event(db, task_id or "", current["package_generation"] if current else 0,
                                   "handoff_superseded", dispatcher,
                                   {"handoff_id": handoff_id, "kind": handoff["kind"],
                                    "prior_generation": handoff["package_generation"]}, now)
                db.commit()
                return {"reserved": False, "reason": "stale_scope_or_status", "state": "superseded"}
            db.execute("UPDATE workflow_handoffs SET state='sending',reserved_by=?,reserved_at=?,updated_at=? WHERE handoff_id=?",
                       (dispatcher, now, now, handoff_id))
            row = db.execute("SELECT * FROM workflow_handoffs WHERE handoff_id=?", (handoff_id,)).fetchone()
            db.commit()
            return {"reserved": True, "handoff": self._handoff_dict(row)}
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def reserve_board_publish(self, handoff_id: str, publisher: str) -> dict[str, Any]:
        publisher = self._required_text(publisher, "publisher", 200)
        db = self._tx()
        now = time.time()
        try:
            handoff = db.execute("SELECT * FROM workflow_handoffs WHERE handoff_id=?", (handoff_id,)).fetchone()
            if handoff is None or handoff["kind"] != "board_sync":
                raise ContractError("unknown board publish handoff")
            if handoff["state"] != "pending":
                db.commit()
                return {"reserved": False, "reason": "handoff_not_pending", "state": handoff["state"]}
            payload = json.loads(handoff["payload"])
            stale = False
            for ref in payload.get("task_refs", []):
                row = db.execute("SELECT package_generation,scope_version,status FROM tasks WHERE task_id=?",
                                 (ref["task_id"],)).fetchone()
                if row is None or row["package_generation"] != ref["generation"] \
                        or row["scope_version"] != ref["scope_version"] or row["status"] != ref["status"]:
                    stale = True
                    break
            if stale:
                db.execute("UPDATE workflow_handoffs SET state='superseded',recorded_at=?,updated_at=? WHERE handoff_id=?",
                           (now, now, handoff_id))
                self._append_event(db, "", 0, "board_handoff_superseded", publisher,
                                   {"handoff_id": handoff_id}, now)
                db.commit()
                return {"reserved": False, "reason": "stale_board_projection", "state": "superseded"}
            db.execute("UPDATE workflow_handoffs SET state='sending',reserved_by=?,reserved_at=?,updated_at=? WHERE handoff_id=?",
                       (publisher, now, now, handoff_id))
            row = db.execute("SELECT * FROM workflow_handoffs WHERE handoff_id=?", (handoff_id,)).fetchone()
            db.commit()
            return {"reserved": True, "handoff": self._handoff_dict(row)}
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def _record_handoff(self, handoff_id: str, actor: str, outcome: str,
                        receipt: dict[str, Any] | str | None, expected_kind: str | None) -> dict[str, Any]:
        allowed = ("queued", "unknown", "failed") if expected_kind != "board_sync" else ("submitted", "unknown", "failed")
        if outcome not in allowed:
            raise ContractError("invalid handoff outcome")
        if receipt is not None and not isinstance(receipt, (dict, str)):
            raise ContractError("receipt must be an object, string, or null")
        if isinstance(receipt, str) and len(receipt) > 4000:
            raise ContractError("receipt is too long")
        if isinstance(receipt, dict) and len(canonical(receipt)) > 16000:
            raise ContractError("receipt is too large")
        db = self._tx()
        now = time.time()
        try:
            row = db.execute("SELECT * FROM workflow_handoffs WHERE handoff_id=?", (handoff_id,)).fetchone()
            if row is None or (expected_kind is not None and row["kind"] != expected_kind):
                raise ContractError("unknown handoff_id")
            if row["reserved_by"] != actor:
                raise ContractError("only the reserving dispatcher may record the handoff result")
            encoded_receipt = canonical(receipt) if receipt is not None else None
            if row["state"] == outcome and row["receipt"] == encoded_receipt:
                coalescing_rechecked = False
                if row["kind"] == "board_sync" and outcome == "submitted":
                    # A confirmed submission may safely recheck local coalescing
                    # without resending or changing the stored receipt.
                    self._supersede_pending_board_snapshots(db, row, actor, now)
                    coalescing_rechecked = True
                db.commit()
                return {"handoff_id": handoff_id, "state": outcome, "idempotent": True,
                        "coalescing_rechecked": coalescing_rechecked}
            if row["state"] != "sending":
                raise WorkflowError("handoff is not awaiting a delivery result")
            db.execute("UPDATE workflow_handoffs SET state=?,receipt=?,recorded_at=?,updated_at=? WHERE handoff_id=?",
                       (outcome, encoded_receipt, now, now, handoff_id))
            if row["task_id"]:
                task = db.execute("SELECT package_generation FROM tasks WHERE task_id=?", (row["task_id"],)).fetchone()
                self._append_event(db, row["task_id"], task["package_generation"] if task else row["package_generation"],
                                   "handoff_" + outcome, actor,
                                   {"handoff_id": handoff_id, "kind": row["kind"], "receipt": receipt}, now)
            else:
                db.execute("INSERT INTO workflow_events(event_id,task_id,package_generation,kind,actor,created_at,payload) VALUES(?,NULL,0,?,?,?,?)",
                           (uuid.uuid4().hex, "board_handoff_" + outcome, actor, now,
                            canonical({"handoff_id": handoff_id, "receipt": receipt})))
            if row["kind"] == "board_sync" and outcome == "submitted":
                self._supersede_pending_board_snapshots(db, row, actor, now)
            db.commit()
            return {"handoff_id": handoff_id, "state": outcome, "idempotent": False}
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    @staticmethod
    def _board_snapshot_task_ids(payload: dict[str, Any]) -> list[str] | None:
        """Return a complete, internally consistent board task set, or None."""
        if not isinstance(payload, dict):
            return None
        task_ids = payload.get("task_ids")
        task_refs = payload.get("task_refs")
        if not isinstance(task_ids, list) or not task_ids \
                or any(not isinstance(item, str) or not item for item in task_ids) \
                or len(task_ids) != len(set(task_ids)):
            return None
        if not isinstance(task_refs, list) or not task_refs \
                or any(not isinstance(ref, dict) or not isinstance(ref.get("task_id"), str)
                       or not ref.get("task_id") for ref in task_refs):
            return None
        tasks = payload.get("tasks")
        if not isinstance(tasks, list) or not tasks \
                or any(not isinstance(task, dict) or not isinstance(task.get("id"), str)
                       or not task.get("id") for task in tasks):
            return None
        ref_ids = [ref["task_id"] for ref in task_refs]
        projection_ids = [task["id"] for task in tasks]
        if len(ref_ids) != len(set(ref_ids)) or set(ref_ids) != set(task_ids) \
                or len(projection_ids) != len(set(projection_ids)) \
                or set(projection_ids) != set(task_ids):
            return None
        return sorted(task_ids)

    @staticmethod
    def _board_snapshot_refs(payload: dict[str, Any]) -> dict[str, dict[str, Any]] | None:
        """Return unique, versioned refs for a structurally valid board snapshot."""
        task_ids = Workflow._board_snapshot_task_ids(payload)
        refs = payload.get("task_refs") if isinstance(payload, dict) else None
        if task_ids is None or not isinstance(refs, list):
            return None
        parsed: dict[str, dict[str, Any]] = {}
        for ref in refs:
            generation = ref.get("generation")
            scope_version = ref.get("scope_version")
            status = ref.get("status")
            if type(generation) is not int or generation < 1 \
                    or not isinstance(scope_version, str) or not scope_version \
                    or not isinstance(status, str) or not status:
                return None
            parsed[ref["task_id"]] = ref
        return parsed

    def _supersede_pending_board_snapshots(self, db: sqlite3.Connection, replacement,
                                           actor: str, now: float) -> None:
        replacement_payload = json.loads(replacement["payload"])
        replacement_ids = self._board_snapshot_task_ids(replacement_payload)
        replacement_refs = self._board_snapshot_refs(replacement_payload)
        role = replacement_payload.get("role")
        thread_id = replacement_payload.get("thread_id")
        if replacement_ids is None or replacement_refs is None \
                or not isinstance(role, str) or not role \
                or not isinstance(thread_id, str) or not thread_id \
                or replacement["recipient"] != thread_id:
            return

        # A receipt may arrive after task state changed while publication was
        # in flight. Only a snapshot still matching the current tasks can
        # replace older pending snapshots.
        for task_id, ref in replacement_refs.items():
            current = db.execute("SELECT package_generation,scope_version,status FROM tasks WHERE task_id=?",
                                 (task_id,)).fetchone()
            if current is None or current["package_generation"] != ref["generation"] \
                    or current["scope_version"] != ref["scope_version"] \
                    or current["status"] != ref["status"]:
                return
        rows = db.execute("""SELECT * FROM workflow_handoffs
                             WHERE kind='board_sync' AND state='pending' AND recipient=? AND created_at<?
                             ORDER BY created_at, handoff_id""",
                          (thread_id, replacement["created_at"])).fetchall()
        for prior in rows:
            try:
                prior_payload = json.loads(prior["payload"])
            except (TypeError, json.JSONDecodeError):
                continue
            prior_ids = self._board_snapshot_task_ids(prior_payload)
            prior_refs = self._board_snapshot_refs(prior_payload)
            if prior_ids is None or prior_refs is None or not set(prior_ids).issubset(replacement_ids) \
                    or prior_payload.get("role") != role \
                    or prior_payload.get("thread_id") != thread_id:
                continue
            compatible = True
            for task_id in prior_ids:
                old_ref = prior_refs[task_id]
                new_ref = replacement_refs[task_id]
                if old_ref["generation"] > new_ref["generation"]:
                    compatible = False
                    break
                if old_ref["generation"] == new_ref["generation"] \
                        and old_ref["scope_version"] != new_ref["scope_version"]:
                    compatible = False
                    break
            if not compatible:
                continue
            changed = db.execute("""UPDATE workflow_handoffs
                                   SET state='superseded',recorded_at=?,updated_at=?
                                   WHERE handoff_id=? AND kind='board_sync' AND state='pending'""",
                                 (now, now, prior["handoff_id"])).rowcount
            if not changed:
                continue
            event_payload = {"handoff_id": prior["handoff_id"],
                             "replacement_handoff_id": replacement["handoff_id"],
                             "role": role, "thread_id": thread_id,
                             "task_ids": replacement_ids}
            db.execute("""INSERT INTO workflow_events(event_id,task_id,package_generation,kind,actor,created_at,payload)
                          VALUES(?,NULL,0,'board_handoff_superseded',?,?,?)""",
                       (uuid.uuid4().hex, actor, now, canonical(event_payload)))

    def record_handoff(self, handoff_id: str, dispatcher: str, outcome: str,
                       receipt: dict[str, Any] | str | None = None) -> dict[str, Any]:
        return self._record_handoff(handoff_id, dispatcher, outcome, receipt, None)

    def reconcile_handoff(self, handoff_id: str, owner: str, outcome: str,
                           receipt: dict[str, Any] | str | None, evidence: str) -> dict[str, Any]:
        owner = self._required_text(owner, "owner", 200)
        evidence = self._required_text(evidence, "evidence")
        if outcome not in ("queued", "unknown"):
            raise ContractError("owner reconciliation outcome must be queued or unknown")
        if receipt is not None and not isinstance(receipt, (dict, str)):
            raise ContractError("receipt must be an object, string, or null")
        if isinstance(receipt, str) and len(receipt) > 4000:
            raise ContractError("receipt is too long")
        if isinstance(receipt, dict) and len(canonical(receipt)) > 16000:
            raise ContractError("receipt is too large")
        db = self._tx()
        now = time.time()
        try:
            handoff = db.execute("SELECT * FROM workflow_handoffs WHERE handoff_id=?", (handoff_id,)).fetchone()
            if handoff is None or handoff["kind"] not in ("ready", "blocked", "result") or not handoff["task_id"]:
                raise ContractError("unknown workflow handoff")
            task = db.execute("SELECT * FROM tasks WHERE task_id=?", (handoff["task_id"],)).fetchone()
            if task is None or task["acceptor"] != owner:
                raise ContractError("only the task's named acceptor may reconcile its handoff")
            if task["package_generation"] != handoff["package_generation"] \
                    or task["scope_version"] != handoff["scope_version"]:
                raise WorkflowError("handoff belongs to an obsolete package generation or scope")
            encoded_receipt = canonical(receipt) if receipt is not None else None
            event_payload = {"handoff_id": handoff_id, "outcome": outcome,
                             "receipt": receipt, "evidence": evidence}
            if handoff["state"] == outcome:
                prior = db.execute("""SELECT event_id,payload FROM workflow_events WHERE task_id=?
                                     AND package_generation=? AND kind='handoff_reconciled'
                                     ORDER BY event_seq DESC LIMIT 1""",
                                   (handoff["task_id"], handoff["package_generation"])).fetchone()
                if prior and json.loads(prior["payload"]) == event_payload:
                    db.commit()
                    return {"handoff_id": handoff_id, "state": outcome,
                            "event_id": prior["event_id"], "idempotent": True}
            if handoff["state"] not in ("sending", "unknown"):
                raise WorkflowError("only sending or unknown handoffs may be reconciled")
            if handoff["state"] == "unknown" and outcome == "unknown" \
                    and handoff["receipt"] == encoded_receipt:
                prior = db.execute("""SELECT event_id,payload FROM workflow_events WHERE task_id=?
                                     AND package_generation=? AND kind='handoff_reconciled'
                                     ORDER BY event_seq DESC LIMIT 1""",
                                   (handoff["task_id"], handoff["package_generation"])).fetchone()
                if prior and json.loads(prior["payload"]) == event_payload:
                    db.commit()
                    return {"handoff_id": handoff_id, "state": outcome,
                            "event_id": prior["event_id"], "idempotent": True}
            db.execute("UPDATE workflow_handoffs SET state=?,receipt=?,recorded_at=?,updated_at=? WHERE handoff_id=?",
                       (outcome, encoded_receipt, now, now, handoff_id))
            event_id = self._append_event(db, handoff["task_id"], handoff["package_generation"],
                                          "handoff_reconciled", owner, event_payload, now)
            db.commit()
            return {"handoff_id": handoff_id, "state": outcome,
                    "event_id": event_id, "idempotent": False}
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def record_board_publish(self, handoff_id: str, publisher: str, outcome: str,
                             receipt: dict[str, Any] | str | None = None) -> dict[str, Any]:
        return self._record_handoff(handoff_id, publisher, outcome, receipt, "board_sync")

    def reconcile_board_publish(self, handoff_id: str, owner: str, outcome: str,
                                receipt: dict[str, Any] | str | None, evidence: str) -> dict[str, Any]:
        owner = self._required_text(owner, "owner", 200)
        evidence = self._required_text(evidence, "evidence")
        if outcome not in ("submitted", "unknown"):
            raise ContractError("owner reconciliation outcome must be submitted or unknown")
        if receipt is not None and not isinstance(receipt, (dict, str)):
            raise ContractError("receipt must be an object, string, or null")
        if isinstance(receipt, str) and len(receipt) > 4000:
            raise ContractError("receipt is too long")
        if isinstance(receipt, dict) and len(canonical(receipt)) > 16000:
            raise ContractError("receipt is too large")
        db = self._tx()
        now = time.time()
        try:
            handoff = db.execute("SELECT * FROM workflow_handoffs WHERE handoff_id=?", (handoff_id,)).fetchone()
            if handoff is None or handoff["kind"] != "board_sync":
                raise ContractError("unknown board publish handoff")
            if handoff["state"] != "sending":
                raise WorkflowError("only an interrupted sending board handoff may be reconciled")
            payload = json.loads(handoff["payload"])
            binding = db.execute("SELECT task_ids,bound_by FROM workflow_board_bindings WHERE role=? AND thread_id=?",
                                 (payload["role"], payload["thread_id"])).fetchone()
            bound_ids = json.loads(binding["task_ids"]) if binding else []
            refs = payload.get("task_refs", [])
            if not binding or binding["bound_by"] != owner \
                    or sorted(bound_ids) != sorted(ref["task_id"] for ref in refs):
                raise ContractError("only the binding acceptor may reconcile this board handoff")
            for ref in refs:
                task = db.execute("SELECT acceptor FROM tasks WHERE task_id=?", (ref["task_id"],)).fetchone()
                if not task or task["acceptor"] != owner:
                    raise ContractError("owner does not accept every task in this board binding")
            encoded_receipt = canonical(receipt) if receipt is not None else None
            db.execute("UPDATE workflow_handoffs SET state=?,receipt=?,recorded_at=?,updated_at=? WHERE handoff_id=?",
                       (outcome, encoded_receipt, now, now, handoff_id))
            event_id = uuid.uuid4().hex
            db.execute("""INSERT INTO workflow_events(event_id,task_id,package_generation,kind,actor,created_at,payload)
                          VALUES(?,NULL,0,'board_publish_reconciled',?,?,?)""",
                       (event_id, owner, now, canonical({"handoff_id": handoff_id, "outcome": outcome,
                                                        "evidence": evidence, "receipt": receipt})))
            if outcome == "submitted":
                self._supersede_pending_board_snapshots(db, handoff, owner, now)
            db.commit()
            return {"handoff_id": handoff_id, "state": outcome, "event_id": event_id,
                    "idempotent": False}
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def bind_board(self, role: str, thread_id: str, task_ids: list[str], actor: str) -> dict[str, Any]:
        role = self._required_text(role, "role", 200)
        thread_id = self._required_text(thread_id, "thread_id", 300)
        actor = self._required_text(actor, "actor", 200)
        if not isinstance(task_ids, list) or not task_ids or len(task_ids) > 200 \
                or any(not isinstance(item, str) or not item.strip() for item in task_ids) \
                or len(set(task_ids)) != len(task_ids):
            raise ContractError("task_ids must be a non-empty list of unique task IDs")
        ids = sorted(task_ids)
        db = self._tx()
        now = time.time()
        try:
            for task_id in ids:
                row = db.execute("SELECT acceptor FROM tasks WHERE task_id=?", (task_id,)).fetchone()
                if row is None:
                    raise ContractError("board binding includes an unknown task")
                if row["acceptor"] != actor:
                    raise ContractError("only each task's named acceptor may bind it to a board")
            db.execute("""INSERT INTO workflow_board_bindings(role,thread_id,task_ids,bound_by,updated_at)
                          VALUES(?,?,?,?,?) ON CONFLICT(role,thread_id) DO UPDATE SET
                          task_ids=excluded.task_ids,bound_by=excluded.bound_by,updated_at=excluded.updated_at""",
                       (role, thread_id, canonical(ids), actor, now))
            db.commit()
            return {"role": role, "thread_id": thread_id, "task_ids": ids, "updated_at": now}
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def list_board_bindings(self, role: str | None = None) -> list[dict[str, Any]]:
        query = "SELECT * FROM workflow_board_bindings"
        args: tuple[Any, ...] = ()
        if role is not None:
            query += " WHERE role=?"; args = (role,)
        query += " ORDER BY role,thread_id"
        with closing(self._connect()) as db:
            return [{"role": row["role"], "thread_id": row["thread_id"],
                     "task_ids": json.loads(row["task_ids"]), "bound_by": row["bound_by"],
                     "updated_at": row["updated_at"]} for row in db.execute(query, args).fetchall()]

    def list_board(self, task_ids: list[str] | None = None, limit: int = 100) -> dict[str, Any]:
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ContractError("limit must be 1..500")
        if task_ids is not None and (not isinstance(task_ids, list) or len(task_ids) > 200
                                     or any(not isinstance(item, str) for item in task_ids)):
            raise ContractError("task_ids must be a list of task ID strings")
        with closing(self._connect()) as db:
            if task_ids is None:
                rows = db.execute("SELECT * FROM tasks ORDER BY updated_at DESC,task_id LIMIT ?", (limit,)).fetchall()
            else:
                rows = []
                for task_id in task_ids[:limit]:
                    row = db.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
                    if row:
                        rows.append(row)
            tasks = []
            for row in rows:
                events = db.execute("""SELECT kind,payload,event_id,created_at,package_generation
                                       FROM workflow_events WHERE task_id=? AND package_generation=? ORDER BY event_seq""",
                                    (row["task_id"], row["package_generation"])).fetchall()
                decoded = [(event, json.loads(event["payload"])) for event in events]
                progress = next((payload for event, payload in reversed(decoded)
                                 if event["kind"] in ("progress", "checkpoint")), None)
                last_progress_at = next((event["created_at"] for event in reversed(events)
                                         if event["kind"] == "progress"), None)
                checkpoint = self._checkpoint_snapshot(db, row["task_id"], row["package_generation"])
                authorized, auth_decision = self._execution_decision(db, row["task_id"])
                blocker_event = next((payload for event, payload in reversed(decoded)
                                      if row["status"] == "blocked"
                                      and event["kind"] in ("blocked", "result_rejected")), None)
                owner_analysis = next((payload for event, payload in reversed(decoded)
                                      if event["kind"] == "owner_analysis"), None)
                acceptance_evidence = None
                if row["status"] in ("result", "accepted") and row["result"]:
                    acceptance_evidence = json.loads(row["result"])
                spec = json.loads(row["payload"]).get("package_spec")
                if row["status"] == "accepted":
                    ready_downstream = []
                    unfinished_downstream = []
                    children = db.execute("""SELECT * FROM tasks WHERE EXISTS
                        (SELECT 1 FROM json_each(tasks.dependencies) WHERE value=?)""",
                        (row["task_id"],)).fetchall()
                    for candidate in children:
                        candidate_authorized, _ = self._execution_decision(db, candidate["task_id"])
                        if candidate["status"] == "submitted" and candidate_authorized and self._dependencies_accepted(db, candidate):
                            ready_downstream.append(candidate["task_id"])
                        elif candidate["status"] != "accepted":
                            unfinished_downstream.append(candidate["task_id"] + " [" + candidate["status"] + "]")
                    next_action = ("continue ready dependent package(s): " + ", ".join(sorted(ready_downstream))) \
                        if ready_downstream else ("follow existing dependent package(s): " + ", ".join(sorted(unfinished_downstream))) \
                        if unfinished_downstream else "wait for the acceptor to define the next package"
                elif row["status"] == "result":
                    next_action = "await named acceptor review of the recorded result"
                else:
                    next_action = (owner_analysis or blocker_event or progress or {}).get("next_action") \
                        or (spec or {}).get("next_action")
                tasks.append({"task_id": row["task_id"], "status": row["status"],
                              "worker": row["worker"], "acceptor": row["acceptor"],
                              "dependencies": json.loads(row["dependencies"]),
                              "package_ref": row["package_ref"],
                              "goal": spec.get("goal") if spec else None,
                              "last_valid_action": (blocker_event or {}).get("last_valid_action")
                                  or (progress or {}).get("action"),
                              "last_valid_action_at": last_progress_at,
                              "blocker": (blocker_event.get("blocker") or blocker_event.get("reason"))
                                  if blocker_event else None,
                              "blocker_evidence": blocker_event.get("evidence") if blocker_event else None,
                              "owner_analysis": owner_analysis.get("analysis") if owner_analysis else None,
                              "owner_analysis_evidence": owner_analysis.get("evidence") if owner_analysis else None,
                              "owner_analysis_disposition": owner_analysis.get("disposition") if owner_analysis else None,
                              "next_action": next_action,
                              "execution_authorization": {"authorized": authorized,
                                  "decision": auth_decision.get("decision") if auth_decision else "default_authorized",
                                  "event_id": auth_decision.get("event_id") if auth_decision else None,
                                  "reason": auth_decision.get("reason") if auth_decision else None,
                                  "actor": auth_decision.get("actor") if auth_decision else None},
                              "resume_checkpoint": checkpoint,
                              "updated_at": row["updated_at"], "package_generation": row["package_generation"],
                              "scope_version": row["scope_version"],
                              "acceptance": {"state": ("accepted" if row["acceptance_decision"] is not None
                                                         else "unknown") if row["status"] == "accepted"
                                             else ("pending" if row["status"] == "result" else "not_ready"),
                                             "scope_version": row["scope_version"],
                                             "decision": row["acceptance_decision"],
                                             "evidence": acceptance_evidence},
                              "package_spec": spec, "legacy": spec is None})
            proposals = []
            for proposal in db.execute("SELECT * FROM workflow_task_proposals WHERE status='proposed' ORDER BY updated_at DESC,proposal_id LIMIT ?", (limit,)).fetchall():
                payload = json.loads(proposal["payload"])
                spec = payload.get("package_spec", {})
                proposals.append({"proposal_id": proposal["proposal_id"], "status": proposal["status"],
                                  "proposer": proposal["proposer"], "proposal_type": proposal["proposal_type"],
                                  "priority": proposal["priority"], "task_id": payload.get("task_id"),
                                  "worker": payload.get("worker"), "acceptor": payload.get("acceptor"),
                                  "goal": spec.get("goal"), "next_action": spec.get("next_action"),
                                  "created_at": proposal["created_at"], "updated_at": proposal["updated_at"]})
            return {"tasks": tasks, "proposals": proposals}

    def prepare_board_publish(self, report_id: str, role: str, thread_id: str,
                              payload: dict[str, Any], task_ids: list[str] | None = None) -> dict[str, Any]:
        report_id = self._required_text(report_id, "report_id", 200)
        role = self._required_text(role, "role", 200)
        thread_id = self._required_text(thread_id, "thread_id", 300)
        if not isinstance(payload, dict) or len(canonical(payload)) > 100000:
            raise ContractError("board payload must be an object of at most 100000 encoded characters")
        db = self._tx()
        now = time.time()
        try:
            binding = db.execute("SELECT task_ids FROM workflow_board_bindings WHERE role=? AND thread_id=?",
                                 (role, thread_id)).fetchone()
            if not binding:
                raise ContractError("board role/thread is not bound")
            bound_ids = json.loads(binding["task_ids"])
            selected = bound_ids if task_ids is None else task_ids
            if not isinstance(selected, list) or any(not isinstance(item, str) for item in selected) \
                    or len(selected) != len(set(selected)) or sorted(selected) != sorted(bound_ids):
                raise ContractError("board publication task_ids must exactly match the bound allowlist")
            refs = []
            for task_id in bound_ids:
                row = db.execute("SELECT task_id,package_generation,scope_version,status,worker,acceptor FROM tasks WHERE task_id=?",
                                 (task_id,)).fetchone()
                if row is None:
                    raise WorkflowError("bound board task disappeared")
                refs.append({"task_id": task_id, "generation": row["package_generation"],
                             "scope_version": row["scope_version"], "status": row["status"]})
            enriched = {**payload, "report_id": report_id, "role": role, "thread_id": thread_id,
                        "task_ids": bound_ids, "task_refs": refs}
            fingerprint = hashlib.sha256(canonical(enriched).encode("utf-8")).hexdigest()
            handoff_id = "board:" + report_id
            old = db.execute("SELECT * FROM workflow_handoffs WHERE handoff_id=?", (handoff_id,)).fetchone()
            if old:
                if old["kind"] != "board_sync" or json.loads(old["payload"]).get("fingerprint") != fingerprint:
                    raise ContractError("report_id already exists with a different board payload or scope")
                db.commit()
                return {"handoff": self._handoff_dict(old), "idempotent": True}
            event_id = uuid.uuid4().hex
            db.execute("INSERT INTO workflow_events(event_id,task_id,package_generation,kind,actor,created_at,payload) VALUES(?,NULL,0,'board_publish_prepared',?,?,?)",
                       (event_id, role, now, canonical({"report_id": report_id, "thread_id": thread_id,
                                                       "task_ids": bound_ids, "fingerprint": fingerprint})))
            enriched["fingerprint"] = fingerprint
            handoff = self._create_handoff(db, event_id=event_id, task_id=None, generation=0,
                                           scope_version=None, recipient=thread_id, kind="board_sync",
                                           payload=enriched, now=now, handoff_id=handoff_id)
            row = db.execute("SELECT * FROM workflow_handoffs WHERE handoff_id=?", (handoff_id,)).fetchone()
            db.commit()
            return {"handoff": self._handoff_dict(row), "idempotent": False}
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def list_task_events(self, task_id: str, after_event_id: str | None = None,
                         limit: int = 100) -> list[dict[str, Any]]:
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ContractError("limit must be 1..500")
        with closing(self._connect()) as db:
            offset = 0
            if after_event_id is not None:
                anchor = db.execute("SELECT event_seq FROM workflow_events WHERE event_id=? AND task_id=?",
                                    (after_event_id, task_id)).fetchone()
                if not anchor:
                    raise ContractError("after_event_id does not belong to this task")
                offset = anchor["event_seq"]
            rows = db.execute("""SELECT event_id,task_id,package_generation,kind,actor,created_at,payload
                                 FROM workflow_events WHERE task_id=? AND event_seq>? ORDER BY event_seq LIMIT ?""",
                              (task_id, offset, limit)).fetchall()
            return [{"event_id": row["event_id"], "task_id": row["task_id"],
                     "generation": row["package_generation"], "kind": row["kind"],
                     "actor": row["actor"], "created_at": row["created_at"],
                     "payload": json.loads(row["payload"])} for row in rows]


def _load(path: str) -> Any:
    return _json(Path(path).read_text(encoding="utf-8"), path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Durable workflow package metadata state machine; never runs package commands")
    parser.add_argument("--state", required=True, help="explicit SQLite state file path")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("submit"); p.add_argument("--contract", required=True)
    p = sub.add_parser("claim"); p.add_argument("--actor", required=True); p.add_argument("--lease-seconds", type=int, default=900)
    p = sub.add_parser("start"); p.add_argument("--task-id", required=True); p.add_argument("--actor", required=True); p.add_argument("--token", required=True)
    p = sub.add_parser("result"); p.add_argument("--task-id", required=True); p.add_argument("--actor", required=True); p.add_argument("--token", required=True); p.add_argument("--result-file", required=True)
    p = sub.add_parser("accept"); p.add_argument("--task-id", required=True); p.add_argument("--actor", required=True); p.add_argument("--decision", required=True)
    p = sub.add_parser("recover"); p.add_argument("--task-id", required=True); p.add_argument("--actor", required=True); p.add_argument("--confirm-no-inflight", action="store_true")
    p = sub.add_parser("pending"); p = sub.add_parser("ready")
    args = parser.parse_args(argv)
    try:
        wf = Workflow(args.state)
        if args.command == "submit": result = wf.submit(_load(args.contract))
        elif args.command == "claim": result = wf.claim(args.actor, args.lease_seconds)
        elif args.command == "start": result = wf.start(args.task_id, args.actor, args.token)
        elif args.command == "result": result = wf.result(args.task_id, args.actor, args.token, _load(args.result_file))
        elif args.command == "accept": result = wf.accept(args.task_id, args.actor, args.decision)
        elif args.command == "recover": result = wf.recover(args.task_id, args.actor, args.confirm_no_inflight)
        else: result = wf.list_tasks(args.command)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except WorkflowError as exc:
        print(json.dumps({"error": str(exc), "exit_code": exc.exit_code}, ensure_ascii=False), file=sys.stderr)
        return exc.exit_code
    except (OSError, sqlite3.Error) as exc:
        print(json.dumps({"error": str(exc), "exit_code": 4}, ensure_ascii=False), file=sys.stderr)
        return 4


if __name__ == "__main__":
    raise SystemExit(main())
