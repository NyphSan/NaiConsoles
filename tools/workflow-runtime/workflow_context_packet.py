"""Validate a task-bound context packet and provide bounded, hash-checked source pages."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path, PurePosixPath
import re
from typing import Any, Mapping


class ContextPacketError(ValueError):
    """A context packet or its referenced source is missing or outside its contract."""


_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_PACKET_KEYS = {"schema_version", "task_id", "scope_version", "generation", "facts",
                "current_state", "corrections", "open_items", "next_action", "sources"}
_SOURCE_KEYS = {"id", "path", "sha256", "line_start", "line_end"}
_MAX_PACKET_BYTES = 32 * 1024
_MAX_PAGE_LINES = 40
_MAX_PAGE_BYTES = 8 * 1024


def _relative(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value or "\\" in value or "\x00" in value:
        raise ContextPacketError(f"{label}_must_be_canonical_relative_posix_path")
    path = PurePosixPath(value)
    if path.is_absolute() or not path.parts or any(part in ("", ".", "..") for part in path.parts):
        raise ContextPacketError(f"{label}_must_be_canonical_relative_posix_path")
    if path.as_posix() != value or ":" in path.parts[0]:
        raise ContextPacketError(f"{label}_must_be_canonical_relative_posix_path")
    return value


def _checked_file(root: Path, relative: str) -> Path:
    current = root
    for part in PurePosixPath(relative).parts:
        current = current / part
        if current.is_symlink():
            raise ContextPacketError("context_source_symlink_refused")
    try:
        path = current.resolve(strict=True)
        path.relative_to(root)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ContextPacketError("context_source_path_outside_or_missing") from exc
    if not path.is_file():
        raise ContextPacketError("context_source_not_file")
    return path


def _root_directory(binding: Mapping[str, Any]) -> Path:
    raw = binding.get("artifact_root")
    if not isinstance(raw, str) or not raw.strip():
        raise ContextPacketError("binding_artifact_root_required")
    supplied = Path(raw)
    try:
        if supplied.is_symlink():
            raise ContextPacketError("artifact_root_symlink_refused")
        root = supplied.resolve(strict=True)
    except OSError as exc:
        raise ContextPacketError("artifact_root_unavailable") from exc
    if not root.is_dir():
        raise ContextPacketError("artifact_root_must_be_directory")
    return root


def _read_packet(root: Path, relative: str) -> dict[str, Any]:
    path = _checked_file(root, relative)
    if path.stat().st_size > _MAX_PACKET_BYTES:
        raise ContextPacketError("context_packet_size_limit")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ContextPacketError("context_packet_unreadable_or_invalid_json") from exc
    if not isinstance(value, dict) or set(value) != _PACKET_KEYS:
        raise ContextPacketError("context_packet_shape_invalid")
    return value


def _source_stats(path: Path, expected_sha256: str) -> int:
    digest = hashlib.sha256()
    line_count = 0
    try:
        with path.open("rb") as stream:
            for raw_line in stream:
                digest.update(raw_line)
                raw_line.decode("utf-8")
                line_count += 1
    except (OSError, UnicodeDecodeError) as exc:
        raise ContextPacketError("context_source_not_readable_utf8") from exc
    if digest.hexdigest() != expected_sha256:
        raise ContextPacketError("context_source_sha256_mismatch")
    return line_count


def load_context_packet(binding: Mapping[str, Any], spec: Mapping[str, Any], *,
                        task_id: str, generation: int, scope_version: str) -> dict[str, Any] | None:
    """Return a validated packet with source metadata, or None for legacy packages."""
    reference = binding.get("context_packet")
    if reference is None:
        return None
    relative = _relative(reference, "context_packet")
    inputs = spec.get("inputs")
    if not isinstance(inputs, list) or relative not in inputs:
        raise ContextPacketError("context_packet_not_referenced_by_package_inputs")
    root = _root_directory(binding)
    packet = _read_packet(root, relative)
    if packet["schema_version"] != "dispatch-context-v1":
        raise ContextPacketError("context_packet_schema_version_mismatch")
    if packet["task_id"] != task_id or type(packet["generation"]) is not int \
            or packet["generation"] != generation or packet["scope_version"] != scope_version:
        raise ContextPacketError("context_packet_identity_mismatch")
    for key in ("facts", "corrections", "open_items"):
        if not isinstance(packet[key], list) or any(not isinstance(item, str) or not item.strip()
                                                    for item in packet[key]):
            raise ContextPacketError(f"context_packet_{key}_invalid")
    if not isinstance(packet["current_state"], list) or any(
            not isinstance(item, str) or not item.strip() for item in packet["current_state"]):
        raise ContextPacketError("context_packet_current_state_invalid")
    if not isinstance(packet["next_action"], str) or not packet["next_action"].strip():
        raise ContextPacketError("context_packet_next_action_invalid")
    sources = packet["sources"]
    if not isinstance(sources, list) or len(sources) > 64:
        raise ContextPacketError("context_packet_sources_invalid")
    normalized: list[dict[str, Any]] = []
    ids: set[str] = set()
    for source in sources:
        if not isinstance(source, dict) or set(source) != _SOURCE_KEYS:
            raise ContextPacketError("context_packet_source_shape_invalid")
        source_id = source["id"]
        if not isinstance(source_id, str) or not source_id.strip() or len(source_id) > 128 \
                or source_id in ids:
            raise ContextPacketError("context_packet_source_id_invalid")
        ids.add(source_id)
        path_text = _relative(source["path"], "context_source_path")
        digest = source["sha256"]
        start, end = source["line_start"], source["line_end"]
        if not isinstance(digest, str) or not _SHA256.fullmatch(digest):
            raise ContextPacketError("context_source_sha256_invalid")
        if type(start) is not int or type(end) is not int or start < 1 or end < start:
            raise ContextPacketError("context_source_line_range_invalid")
        source_path = _checked_file(root, path_text)
        total_lines = _source_stats(source_path, digest)
        if end > total_lines:
            raise ContextPacketError("context_source_line_range_out_of_bounds")
        normalized.append({"id": source_id, "path": path_text, "sha256": digest,
                           "line_start": start, "line_end": end, "total_lines": total_lines})
    packet["sources"] = normalized
    return packet


def context_packet_summary(packet: Mapping[str, Any]) -> dict[str, Any]:
    """Public task facts only; source bodies remain available solely through read_input."""
    return {key: packet[key] for key in _PACKET_KEYS}


def read_source_page(binding: Mapping[str, Any], packet: Mapping[str, Any], *,
                     source_id: str, start_line: int, max_lines: int) -> dict[str, Any]:
    if not isinstance(source_id, str) or type(start_line) is not int or type(max_lines) is not int:
        raise ContextPacketError("read_input_arguments_invalid")
    if max_lines < 1 or max_lines > _MAX_PAGE_LINES:
        raise ContextPacketError("read_input_page_size_out_of_bounds")
    source = next((item for item in packet["sources"] if item["id"] == source_id), None)
    if source is None:
        raise ContextPacketError("read_input_source_not_declared")
    allowed_start, allowed_end = source["line_start"], source["line_end"]
    if start_line < allowed_start or start_line > allowed_end:
        raise ContextPacketError("read_input_start_line_out_of_bounds")
    end_line = min(allowed_end, start_line + max_lines - 1)
    root = _root_directory(binding)
    path = _checked_file(root, source["path"])
    digest = hashlib.sha256()
    selected: list[str] = []
    selected_bytes = 0
    oversized_page = False
    line_no = 0
    try:
        with path.open("rb") as stream:
            for raw_line in stream:
                digest.update(raw_line)
                line_no += 1
                decoded = raw_line.decode("utf-8")
                if start_line <= line_no <= end_line:
                    if selected_bytes + len(raw_line) > _MAX_PAGE_BYTES:
                        oversized_page = True
                    elif not oversized_page:
                        selected.append(decoded)
                        selected_bytes += len(raw_line)
    except (OSError, UnicodeDecodeError) as exc:
        raise ContextPacketError("context_source_not_readable_utf8") from exc
    if digest.hexdigest() != source["sha256"]:
        raise ContextPacketError("context_source_sha256_mismatch")
    if oversized_page:
        raise ContextPacketError("read_input_page_byte_limit_exceeded")
    if line_no != source["total_lines"] or len(selected) != end_line - start_line + 1:
        raise ContextPacketError("context_source_line_count_changed")
    next_line = end_line + 1 if end_line < allowed_end else None
    return {"source_id": source_id, "path": source["path"], "start_line": start_line,
            "end_line": end_line, "next_line": next_line, "complete": next_line is None,
            "total_lines": source["total_lines"], "sha256": source["sha256"],
            "text": "".join(selected)}


def max_page_lines() -> int:
    return _MAX_PAGE_LINES
