#!/usr/bin/env python3
"""Local viewer for the prompt and prompt/answer JSONL files under data/.

    python scripts/viewer/viewer.py            # http://127.0.0.1:8765
    python scripts/viewer/viewer.py --port 9000 --open

Standard library only. Serves on localhost and only reads the files it lists.
"""
import argparse
import json
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
DATA = ROOT / "data"
# Prompt and answer files only. Corpus dumps and transcripts are not conversations.
PATTERNS = ["hf/**/*.jsonl", "prompt*.jsonl", "answers/*.jsonl"]
SKIP = ("transcripts",)


def list_files():
    seen, out = set(), []
    for pat in PATTERNS:
        for p in sorted(DATA.glob(pat)):
            if p in seen or any(s in p.name for s in SKIP):
                continue
            seen.add(p)
            with open(p, "rb") as f:
                rows = sum(1 for line in f if line.strip())
            out.append({"path": p.relative_to(DATA).as_posix(), "rows": rows, "size": p.stat().st_size})
    return out


def allowed(rel):
    """Only files that list_files() would show: .jsonl under data/, matching PATTERNS, not skipped."""
    p = (DATA / rel).resolve()
    listed = {(DATA / f["path"]).resolve() for f in list_files()}
    return p if p in listed else None


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        url = urlparse(self.path)
        if url.path in ("/", "/index.html"):
            return self.send(200, "text/html; charset=utf-8", (HERE / "index.html").read_bytes())
        if url.path == "/api/files":
            return self.send(200, "application/json", json.dumps(list_files()).encode())
        if url.path == "/api/file":
            p = allowed(parse_qs(url.query).get("path", [""])[0])
            if p:
                return self.send(200, "application/x-ndjson; charset=utf-8", p.read_bytes())
        self.send(404, "text/plain", b"not found")

    def send(self, code, ctype, body):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--open", action="store_true", help="open the viewer in the default browser")
    a = ap.parse_args()
    url = f"http://127.0.0.1:{a.port}/"
    server = ThreadingHTTPServer(("127.0.0.1", a.port), Handler)
    print(f"Viewer on {url}  ({len(list_files())} files under {DATA})  Ctrl+C to stop")
    if a.open:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
