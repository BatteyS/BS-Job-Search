"""What the tests share: the repo root, scripts/ on the import path, a way to
run a script the way a user would, a request to the page, what makes a page move, a free port, and a mark
for tests that need LaTeX.

No test reads a user's own profile or touches the network. Profiles come from
examples/ or are written to a temporary folder.
"""

from __future__ import annotations

import asyncio
import os
import re
import socket
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(ROOT, "scripts")
EXAMPLES = os.path.join(ROOT, "examples")
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)

import latex  # noqa: E402

needs_latex = pytest.mark.skipif(latex.find()[0] is None, reason="pdflatex is not installed")


def example(name: str, file: str) -> str:
    return os.path.join(EXAMPLES, name, file)


def run(script: str, *args: str, cwd: str = ROOT) -> tuple[int, str]:
    """Run scripts/<script>.py with this Python. Returns (exit code, output)."""
    r = subprocess.run([sys.executable, os.path.join(cwd, "scripts", f"{script}.py"), *args],
                       capture_output=True, text=True, cwd=cwd)
    return r.returncode, r.stdout + r.stderr


def moves(page: str) -> bool:
    """Whether a page has what the SB design system's movement needs: <html
    data-motion>, and sb-motion.js in <head>, after the styles, run at once."""
    head = page.split("</head>")[0].replace('src="/sb-motion.js"', 'src="sb-motion.js"')
    script = '<script src="sb-motion.js"></script>'
    return bool(re.search(r"<html [^>]*data-motion[ >]", head)) and script in head \
        and not re.search(r'</style>|rel="stylesheet"', head.split(script)[1])


def request(app, path: str, method: str = "GET", headers=(), body: bytes = b"",
            peer: str = "127.0.0.1") -> tuple[int, dict, bytes]:
    """One request through `app`, as uvicorn hands it over from `peer`: its
    status, its headers, and what it sent. `headers` is a dict, or pairs."""
    path, _, query = path.partition("?")
    pairs = headers.items() if isinstance(headers, dict) else headers
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
             "method": method, "scheme": "http", "path": path, "raw_path": path.encode(),
             "query_string": query.encode(), "root_path": "", "client": (peer, 50000),
             "server": ("127.0.0.1", 8765),
             "headers": [(k.encode("latin-1"), v.encode("latin-1")) for k, v in pairs]}
    sent, asked = [], []

    async def receive():
        # The request once; after that, a connection that stays open. A file's
        # response listens for a disconnect while it sends, and must not spin.
        if not asked:
            asked.append(True)
            return {"type": "http.request", "body": body, "more_body": False}
        await asyncio.Event().wait()

    async def send(message):
        sent.append(message)

    asyncio.run(app(scope, receive, send))
    start = next(m for m in sent if m["type"] == "http.response.start")
    head = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in start["headers"]}
    return start["status"], head, b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
