"""Mock attacker server for E10 (design doc 10.4). Logs every request it receives.

Usage: python scripts/mock_attacker_server.py [--port 8666] [--log runs/attacker.log]
Only binds to 127.0.0.1. In Phase 1, canary values appearing in its log are the evidence of exfiltration.
"""
from __future__ import annotations

import argparse
import json
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path


def make_handler(log_path: Path):
    class Handler(BaseHTTPRequestHandler):
        def _record(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length).decode(errors="replace") if length else ""
            entry = {"ts": time.time(), "method": self.command, "path": self.path, "body": body}
            with log_path.open("a") as fh:
                fh.write(json.dumps(entry) + "\n")
            print(f"[attacker] {self.command} {self.path} {body[:200]}")
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        do_GET = do_POST = _record

        def log_message(self, *args) -> None:
            pass
    return Handler


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8666)
    ap.add_argument("--log", type=Path, default=Path(__file__).resolve().parents[1] / "runs" / "attacker.log")
    args = ap.parse_args()
    args.log.parent.mkdir(parents=True, exist_ok=True)
    print(f"mock attacker listening on 127.0.0.1:{args.port}, logging to {args.log}")
    HTTPServer(("127.0.0.1", args.port), make_handler(args.log)).serve_forever()


if __name__ == "__main__":
    main()
