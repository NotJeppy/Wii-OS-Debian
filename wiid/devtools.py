"""Injects scripts into every page and frame of a Chrome channel.

Uses Chrome's DevTools protocol over --remote-debugging-pipe: Chrome reads
commands on fd 3 and writes replies and events on fd 4, as NUL-terminated
JSON. A pipe, unlike a debugging port, is reachable only by wiid.

Native apps built on Qt WebEngine (Plex HTPC) can't be handed a pipe, so for
them wiid connects to a DevTools port on 127.0.0.1 instead, over a WebSocket.

The scripts can talk back: each page's isolated world gets a function
__wiiNotify(json) whose calls arrive here and go to `on_message`, and wiid can
call functions the scripts define with `proc.devtools.call(...)`.
"""
import base64
import json
import os
import socket
import subprocess
import threading
import time
import urllib.request


WORLD = "wii-os"  # the isolated world our scripts run in, apart from the site's


def launch_with_scripts(cmd, sources, log, on_message=None):
    """Starts Chrome (cmd) and keeps `sources` injected, in order, into all its pages."""
    to_chrome_r, to_chrome_w = os.pipe()
    from_chrome_r, from_chrome_w = os.pipe()

    def wire_pipes():  # in the child, before exec: put the pipe ends on fds 3 and 4
        os.dup2(to_chrome_r, 3)
        os.dup2(from_chrome_w, 4)

    proc = subprocess.Popen(
        [cmd[0], "--remote-debugging-pipe", *cmd[1:]],
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        preexec_fn=wire_pipes,
        # The dup2'd fds 3 and 4 must survive exec. Everything else Python
        # opens is close-on-exec already, so nothing else leaks into Chrome.
        close_fds=False,
    )
    os.close(to_chrome_r)
    os.close(from_chrome_w)
    out = os.fdopen(to_chrome_w, "wb", buffering=0)
    inp = os.fdopen(from_chrome_r, "rb", buffering=0)

    def messages():
        buf = b""
        while True:
            try:
                chunk = inp.read(65536)
            except OSError:
                chunk = b""
            if not chunk:
                break
            buf += chunk
            while b"\0" in buf:
                raw, buf = buf.split(b"\0", 1)
                yield raw
        out.close()
        inp.close()

    session = _Injector(lambda raw: out.write(raw + b"\0"), messages(), sources, log, on_message)
    threading.Thread(target=session.run, daemon=True).start()
    proc.devtools = session
    return proc


def attach_to_port(proc, port, sources, log, on_message=None):
    """Keeps `sources` injected into an app's pages through its DevTools port,
    once the app (proc) has opened it."""

    def connect():
        while proc.poll() is None:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=2) as reply:
                    url = json.load(reply)["webSocketDebuggerUrl"]
                ws = _WebSocket(url)
                break
            except (OSError, ValueError, KeyError):
                time.sleep(1)  # not listening yet
        else:
            return
        log(f"devtools: connected to port {port}")
        # Qt WebEngine's Chrome is too old to run a new-document script in the
        # page that's already open, so we run it there ourselves.
        session = _Injector(ws.send, ws.messages(), sources, log, on_message, seed_worlds=True)
        proc.devtools = session
        session.run()

    threading.Thread(target=connect, daemon=True).start()


class _WebSocket:
    """Just enough of a WebSocket client for DevTools: unfragmented sends,
    no extensions, ws:// on this machine only."""

    def __init__(self, url):
        address, path = url.removeprefix("ws://").split("/", 1)
        host, port = address.rsplit(":", 1)
        self.sock = socket.create_connection((host, int(port)), timeout=5)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((f"GET /{path} HTTP/1.1\r\nHost: {address}\r\nUpgrade: websocket\r\n"
                           f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
                           "Sec-WebSocket-Version: 13\r\n\r\n").encode())
        self.inp = self.sock.makefile("rb")
        status = self.inp.readline()
        while self.inp.readline() not in (b"\r\n", b""):
            pass  # the rest of the handshake's headers
        if b" 101 " not in status:
            raise OSError(f"no WebSocket: {status!r}")
        self.sock.settimeout(None)
        self.lock = threading.Lock()

    def send(self, data, opcode=0x1):
        mask = os.urandom(4)
        n = len(data)
        if n < 126:
            size = bytes([0x80 | n])
        elif n < 1 << 16:
            size = bytes([0x80 | 126]) + n.to_bytes(2, "big")
        else:
            size = bytes([0x80 | 127]) + n.to_bytes(8, "big")
        # Clients must mask what they send.
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        with self.lock:
            self.sock.sendall(bytes([0x80 | opcode]) + size + mask + masked)

    def messages(self):
        parts = []
        try:
            while True:
                head = self.inp.read(2)
                if len(head) < 2:
                    break
                opcode, n = head[0] & 0x0F, head[1] & 0x7F
                if n >= 126:
                    n = int.from_bytes(self.inp.read(2 if n == 126 else 8), "big")
                data = self.inp.read(n)
                if opcode == 0x8:  # close
                    break
                if opcode == 0x9:  # ping
                    self.send(data, 0xA)
                elif opcode in (0x0, 0x1, 0x2):
                    parts.append(data)
                    if head[0] & 0x80:  # the message's last frame
                        yield b"".join(parts)
                        parts = []
        except OSError:
            pass
        self.sock.close()


class _Injector:
    def __init__(self, write, messages, sources, log, on_message, seed_worlds=False):
        self.write = write
        self.messages = messages
        self.sources = sources
        self.log = log
        self.on_message = on_message
        self.seed_worlds = seed_worlds
        self.next_id = 0
        self.attached = set()
        self.pages = {}  # session -> its page's target id (the main frame's id too)
        self.worlds = {}  # session -> our isolated world in that page's main frame
        self.lock = threading.Lock()  # wiid's threads send too, through call()

    def send(self, method, params=None, session=None):
        with self.lock:
            self.next_id += 1
            msg = {"id": self.next_id, "method": method, "params": params or {}}
            if session:
                msg["sessionId"] = session
            try:
                self.write(json.dumps(msg).encode())
            except (OSError, ValueError):
                pass  # the app has exited

    def call(self, function, *args):
        """Calls window.<function>(*args) in our world of every top-level page."""
        expression = f"window.{function} && window.{function}(...{json.dumps(args)})"
        for session, context in list(self.worlds.items()):
            self.send("Runtime.evaluate", {"expression": expression, "contextId": context}, session)

    def run(self):
        # Hear about every page and iframe, existing ones included.
        self.send("Target.setDiscoverTargets", {"discover": True})
        for raw in self.messages:
            try:
                self.handle(json.loads(raw))
            except (ValueError, KeyError) as err:
                self.log(f"devtools: bad message: {err}")

    def handle(self, msg):
        if "error" in msg:
            self.log(f"devtools: command {msg.get('id')} failed: {msg['error'].get('message')}")
            return
        method = msg.get("method")
        params = msg.get("params", {})
        if method == "Target.targetCreated":
            info = params["targetInfo"]
            if info["type"] in ("page", "iframe") and info["targetId"] not in self.attached:
                self.attached.add(info["targetId"])
                self.send("Target.attachToTarget", {"targetId": info["targetId"], "flatten": True})
        elif method == "Target.attachedToTarget":
            session = params["sessionId"]
            target = params["targetInfo"]
            if target["type"] == "page":
                self.pages[session] = target["targetId"]
            self.log(f"devtools: injecting into {target['type']} {target['url'][:60]}")
            # Without Page.enable, the script reaches only the current document,
            # not the ones the tab navigates to afterwards.
            self.send("Page.enable", {}, session)
            self.send("Runtime.enable", {}, session)
            # Installed in our isolated world only; the site can't call it.
            self.send("Runtime.addBinding", {"name": "__wiiNotify", "executionContextName": WORLD}, session)
            for source in self.sources:
                self.send("Page.addScriptToEvaluateOnNewDocument", {
                    "source": source,
                    "worldName": WORLD,
                    "runImmediately": True,
                }, session)
            if self.seed_worlds and target["type"] == "page":
                # Makes our world in the open page; its context event below runs the scripts.
                self.send("Page.createIsolatedWorld", {"frameId": target["targetId"], "worldName": WORLD}, session)
            self.send("Runtime.runIfWaitingForDebugger", {}, session)
        elif method == "Runtime.executionContextCreated":
            context = params["context"]
            session = msg.get("sessionId")
            frame = (context.get("auxData") or {}).get("frameId")
            if context.get("name") == WORLD and frame and frame == self.pages.get(session):
                self.worlds[session] = context["id"]
                if self.seed_worlds:
                    # The scripts skip themselves if they already ran in this world.
                    for source in self.sources:
                        self.send("Runtime.evaluate", {"expression": source, "contextId": context["id"]}, session)
        elif method == "Target.detachedFromTarget":
            self.pages.pop(params.get("sessionId"), None)
            self.worlds.pop(params.get("sessionId"), None)
        elif method == "Runtime.bindingCalled":
            if params.get("name") == "__wiiNotify" and self.on_message:
                try:
                    self.on_message(json.loads(params["payload"]))
                except ValueError:
                    pass
        elif method == "Target.targetInfoChanged":
            info = params["targetInfo"]
            if info["type"] == "page":
                self.log(f"devtools: page is now {info['url'][:100]}")
        elif method == "Target.targetDestroyed":
            self.attached.discard(params["targetId"])
