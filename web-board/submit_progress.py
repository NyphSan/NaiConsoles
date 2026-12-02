"""Submit one JSON role report to this machine's shared board."""
from __future__ import annotations

import argparse
import http.client
import ipaddress
import json
import os
from pathlib import Path
from urllib.parse import urlsplit

MAX_PAYLOAD_BYTES = 2 * 1024 * 1024


def loopback_endpoint(url: str) -> tuple[str, int, str]:
    parsed = urlsplit(url)
    if parsed.scheme != "http" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("URL must be a plain HTTP loopback endpoint")
    host = parsed.hostname
    if host.lower() == "localhost":
        host = "127.0.0.1"
    else:
        try:
            if not ipaddress.ip_address(host).is_loopback:
                raise ValueError("URL host must be loopback")
        except ValueError as exc:
            raise ValueError("URL host must be loopback") from exc
    if parsed.path not in ("", "/api/progress"):
        raise ValueError("URL path must be /api/progress")
    return host, parsed.port or 80, "/api/progress"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--file", required=True, type=Path)
    parser.add_argument("--url", default=os.environ.get("NAICONSOLES_BOARD_URL", "http://127.0.0.1:8768/api/progress"))
    args = parser.parse_args()
    try:
        host, port, path = loopback_endpoint(args.url)
        raw = args.file.read_bytes()
        if len(raw) > MAX_PAYLOAD_BYTES:
            raise ValueError("JSON payload exceeds 2 MiB")
        payload = json.loads(raw.decode("utf-8-sig"))
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        connection = http.client.HTTPConnection(host, port, timeout=15)
        connection.request("POST", path, body=raw, headers={"Content-Type": "application/json", "Content-Length": str(len(raw))})
        response = connection.getresponse()
        body = response.read(MAX_PAYLOAD_BYTES + 1)
        connection.close()
        if len(body) > MAX_PAYLOAD_BYTES:
            raise ValueError("server response exceeds 2 MiB")
        print(body.decode("utf-8", errors="replace"))
        return 0 if 200 <= response.status < 300 else 1
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        parser.exit(2, f"submit_progress: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
