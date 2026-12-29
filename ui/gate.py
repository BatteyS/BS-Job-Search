"""A second listener, for one web server on the local network that signs people
in and forwards to this page. It exists only when the BS_GATE_* environment
variables are set; the listener on 127.0.0.1 is the same either way.

    BS_GATE_BIND         the address to listen on, one of this machine's own
    BS_GATE_PEER         the one address answered: the web server's
    BS_GATE_HOST         the name the page is opened by, without https://
    BS_GATE_PORT         the port; the page's own when not set
    BS_GATE_SECRET_FILE  ~/.config/app-gate/secret when not set

The web server proves itself by sending the file's secret as X-App-Gate. The
file is for its owner alone (mode 600) and holds at least 32 characters.

This is not phone access (ui/phone.py). That one is Tailscale forwarding to
127.0.0.1 on a Mac and naming the Tailscale account, and the phone keeps a copy
of the page. Through here nothing is kept on the device, and the page cannot be
quit or restarted."""

from __future__ import annotations

import hmac
import ipaddress
import os
import re
import socket
import stat
import threading
from dataclasses import dataclass, field

KEY = "bs.gate"          # marks a request that passed, in its ASGI scope
RETRY = 10               # seconds between tries while the address cannot be had
NEVER = ("/api/quit", "/api/restart")
REFUSAL = (b"HTTP/1.1 403 Forbidden\r\ncontent-length: 9\r\nconnection: close\r\n"
           b"\r\nForbidden")


@dataclass(frozen=True)
class Config:
    bind: str
    port: int
    peer: str
    host: str
    secret: bytes = field(repr=False)


def from_env(env, port: int) -> Config | None:
    """The gate's settings, or None when none are set. ValueError says what is
    wrong with them, and never holds the secret."""
    if not any(name.startswith("BS_GATE_") for name in env):
        return None
    address = {}
    for name in ("BS_GATE_BIND", "BS_GATE_PEER"):
        try:
            address[name] = ipaddress.IPv4Address(env.get(name, ""))
        except ValueError:
            raise ValueError(f"{name} must be an IPv4 address") from None
        if address[name].is_unspecified:
            raise ValueError(f"{name} must be one address, not all of them")
    host = env.get("BS_GATE_HOST", "").lower()
    if not re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)+", host):
        raise ValueError("BS_GATE_HOST must be a name alone, such as jobs.example.com")
    number = env.get("BS_GATE_PORT") or str(port)
    if not (number.isdigit() and 0 < int(number) < 65536):
        raise ValueError("BS_GATE_PORT must be a port number")
    path = env.get("BS_GATE_SECRET_FILE") or os.path.join(
        env.get("HOME") or os.path.expanduser("~"), ".config", "app-gate", "secret")
    return Config(str(address["BS_GATE_BIND"]), int(number), str(address["BS_GATE_PEER"]),
                  host, _secret(path))


def _secret(path: str) -> bytes:
    try:
        info = os.stat(path)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"the secret file {path} is not a file")
        if os.name == "posix" and info.st_mode & 0o077:
            raise ValueError(f"the secret file {path} is open to others: chmod 600 it")
        with open(path, "rb") as fh:
            secret = fh.read(4096).strip()
    except OSError as exc:
        raise ValueError(f"the secret file {path} cannot be read ({exc.strerror})") from None
    if len(secret) < 32 or not all(0x20 < byte < 0x7F for byte in secret):
        raise ValueError(f"the secret file {path} must hold one secret of at least 32 "
                         "letters, digits or signs")
    return secret


def _allowed(config: Config, scope) -> bool:
    got: dict[bytes, list[bytes]] = {}
    for name, value in scope["headers"]:
        got.setdefault(name.lower(), []).append(value)
    secret = got.get(b"x-app-gate", [])
    if ((scope.get("client") or ("",))[0] != config.peer
            or len(secret) != 1 or not hmac.compare_digest(secret[0], config.secret)
            or got.get(b"host") != [config.host.encode()]
            or scope["path"].rstrip("/\n") in NEVER):
        return False
    origin = got.get(b"origin")
    if origin is None:                       # a change must say where it is from
        return scope["method"] in ("GET", "HEAD")
    return origin == [f"https://{config.host}".encode()]


class Gate:
    """The whole page behind one check, so a new route cannot miss it. What
    passes goes on without the secret, is marked with KEY, and is not to be
    kept by the browser."""

    def __init__(self, app, config: Config):
        self.app, self.config = app, config

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            return
        if not _allowed(self.config, scope):
            await send({"type": "http.response.start", "status": 403,
                        "headers": [(b"content-type", b"text/plain"),
                                    (b"cache-control", b"no-store")]})
            await send({"type": "http.response.body", "body": b"Forbidden"})
            return

        async def unkept(message):
            if message["type"] == "http.response.start":
                headers = [h for h in message["headers"] if h[0].lower() != b"cache-control"]
                message = {**message, "headers": headers + [(b"cache-control", b"no-store")]}
            await send(message)

        headers = [h for h in scope["headers"] if h[0].lower() != b"x-app-gate"]
        # The web server took the request over https: redirects must say so.
        await self.app({**scope, "headers": headers, "scheme": "https", KEY: True}, receive, unkept)


class OnlyPeer(socket.socket):
    """A listening socket that turns every other sender away as it connects, so
    none of them holds a file handle of this process, which the page on this
    computer needs too."""

    peer = ""

    def accept(self):
        link, address = super().accept()
        if address[0] == self.peer:
            return link, address
        with link:
            try:
                link.setblocking(False)
                link.send(REFUSAL)
                link.shutdown(socket.SHUT_WR)
                link.recv(65536)  # closing on unread bytes would reset the answer away
            except OSError:
                pass
        raise BlockingIOError             # asyncio's "nothing to accept just now"


class Listener:
    """The gated listener, on its own thread beside the page's. An address that
    is not up yet, as just after a boot, is tried again until it is."""

    def __init__(self, app, config: Config, grace: float):
        import uvicorn
        # proxy_headers off: the sender is who connected, whatever X-Forwarded-For says.
        self.server = uvicorn.Server(uvicorn.Config(
            Gate(app, config), proxy_headers=False, access_log=False, lifespan="off",
            log_level="warning", server_header=False, timeout_graceful_shutdown=grace))
        self.config, self.grace = config, grace
        self._stopped = threading.Event()
        self._thread = threading.Thread(target=self._serve, name="gate", daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        where, said = (self.config.bind, self.config.port), False
        while not self._stopped.is_set():
            sock = OnlyPeer()
            sock.peer = self.config.peer
            if os.name == "posix":
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind(where)
            except OSError as exc:
                sock.close()
                if not said:
                    print(f"The gated listener cannot listen on {where[0]}:{where[1]} "
                          f"({exc.strerror}); trying again.", flush=True)
                    said = True
                self._stopped.wait(RETRY)
                continue
            print(f"Gated listener on {where[0]}:{where[1]}.", flush=True)
            self.server.run(sockets=[sock])
            return

    def stop(self) -> None:
        self._stopped.set()
        self.server.should_exit = True
        self._thread.join(self.grace + 5)
