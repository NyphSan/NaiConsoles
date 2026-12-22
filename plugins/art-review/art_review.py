"""Opt-in, read-only summary of the local art review service."""
from copy import deepcopy
from http.client import HTTPConnection, HTTPException
import json
from pathlib import Path
import re
import socket
import stat
import threading
from time import monotonic


_MAX_BYTES = 2 * 1024 * 1024
_TIMEOUT = 15.0
_WAIT = 0.25
_TTL = 5.0
_lock = threading.Lock()
_probe = None


def _empty(state):
    return {"state": state, "collections": []}


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate field")
    return fields


def _enabled(home):
    # Do not follow a config symlink or a Windows junction to another installation.
    path = home
    for part in ("var", "config", "art-review.json"):
        path = path / part
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("linked config")
    if not stat.S_ISREG(info.st_mode) or info.st_size > 1024:
        raise ValueError("invalid config file")
    with path.open("rb") as stream:
        raw = stream.read(1025)
    if len(raw) > 1024:
        raise ValueError("oversized config")
    config = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique_fields)
    if not isinstance(config, dict) or set(config) != {"enabled"} or type(config["enabled"]) is not bool:
        raise ValueError("invalid config")
    return config["enabled"]


def _title(value, fallback):
    # Never expose a path, markup or invisible control characters as a title.
    if not isinstance(value, str) or not value.isprintable() or any(c in value for c in "/\\<>"):
        return fallback
    return value.strip()[:96] or fallback


def _summarize(payload):
    if not isinstance(payload, dict) or not isinstance(payload.get("collections"), list):
        raise ValueError("invalid collections")
    collections = []
    seen = set()
    for row in payload["collections"]:
        if not isinstance(row, dict) or not isinstance(row.get("entries"), list):
            raise ValueError("invalid collection")
        key = row.get("id")
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", key) or key in seen:
            raise ValueError("invalid collection id")
        seen.add(key)
        available = accepted = passed = 0
        for entry in row["entries"]:
            if not isinstance(entry, dict) or type(entry.get("available")) is not bool:
                raise ValueError("invalid entry")
            if entry["available"]:
                # The API includes historical items. Both decisions can apply to one item.
                available += 1
                accepted += entry.get("decision") == "ACCEPT"
                passed += entry.get("finalPass") is True
        collections.append({"id": key, "title": _title(row.get("title"), key),
                            "total": len(row["entries"]), "available": available,
                            "accepted": accepted, "passed": passed})
    return {"state": "online", "collections": collections}


def _interrupt(sock):
    # Socket timeouts alone don't bound a peer sending one byte at a time.
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


def _fetch(deadline):
    connection = HTTPConnection("127.0.0.1", 4317, timeout=_TIMEOUT)
    try:
        connection.request("GET", "/api/collections", headers={"Connection": "close"})
        timer = threading.Timer(max(0, deadline - monotonic()), _interrupt, (connection.sock,))
        timer.daemon = True
        timer.start()
        try:
            with connection.getresponse() as response:
                if response.status != 200:
                    return _empty("offline" if response.status >= 500 else "invalid")
                if response.headers.get_content_type() != "application/json":
                    return _empty("invalid")
                length = response.getheader("Content-Length")
                if length is not None and not 0 <= int(length) <= _MAX_BYTES:
                    return _empty("invalid")
                body = response.read(_MAX_BYTES + 1)
                if len(body) > _MAX_BYTES or (length is not None and len(body) != int(length)):
                    return _empty("invalid")
        finally:
            timer.cancel()
    finally:
        connection.close()
    return _summarize(json.loads(body.decode("utf-8"), object_pairs_hook=_unique_fields))


class _Probe:
    def __init__(self, home):
        self.home = home
        self.deadline = monotonic() + _TIMEOUT
        self.done = threading.Event()
        self.result = _empty("offline")
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        try:
            self.result = _fetch(self.deadline)
        except (ValueError, OverflowError, RecursionError):
            self.result = _empty("invalid")
        except (OSError, HTTPException, RuntimeError):
            pass
        finally:
            finished = monotonic()
            if finished >= self.deadline:
                self.result = _empty("offline")
            self.expires = finished + _TTL
            self.done.set()


def overview(home: Path) -> dict | None:
    """Return a sanitized snapshot. Only explicit requests can start a scan."""
    global _probe
    try:
        if not _enabled(home):
            return None
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError):
        return _empty("invalid")

    with _lock:
        if _probe is None or _probe.home != home or (_probe.done.is_set() and monotonic() >= _probe.expires):
            try:
                _probe = _Probe(home)
            except RuntimeError:
                return _empty("offline")
        current = _probe
    if current.done.wait(_WAIT):
        return deepcopy(current.result)
    return _empty("loading" if monotonic() < current.deadline else "offline")
