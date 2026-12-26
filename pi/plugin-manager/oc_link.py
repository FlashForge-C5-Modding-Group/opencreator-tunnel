# The link between a tunneled printer and its SBC: the same small HTTP server on both, so
# oc-plugin and the plugins on either one can use the other. Documented on the OpenCreator
# docs site, "Linking the SBC and the printer".
#
# Nothing listens until the two are linked with `oc-plugin link`. Requests and replies are
# signed with the key typed in then, which itself never crosses the network. A request signs a
# one-time challenge from the machine it goes to, not a timestamp: the printer has no clock
# battery. Signed is not encrypted: others on the network could read what is sent.
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import collections
import hashlib
import hmac
import http.client
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn

PORT = 7135
HELLO_EVERY = 60            # how often each side tells the other where it is
CHALLENGE_LIFE = 30.
MAX_BODY = 4 * 1024 * 1024
RUN_TIMEOUT = 1000          # an install script gets 15 minutes
BEEP_PORT = 8411            # the tunnel bridge's buzzer (c5_socat.py), on the printer
# What the other machine may run here. Not link, boot, sync or moonraker, and install only
# takes ids from the plugin catalog.
REMOTE = ("list", "search", "status", "logs", "install", "update", "remove", "enable", "disable",
          "start", "stop", "restart")
ADDRESS_RE = re.compile(r"^[A-Za-z0-9.-]+$")
LOCAL_HOSTS = ("127.0.0.1:%d", "localhost:%d")


class LinkError(Exception):
    pass


# ---- the saved link ------------------------------------------------------------

def path(p):
    return os.path.join(p.plugins, ".link.json")


def load(p):
    """{"key": hex, "address": the other machine's, "port": its port} or None."""
    try:
        with open(path(p)) as f:
            link = json.load(f)
    except (OSError, ValueError):
        return None
    return link if isinstance(link, dict) and link.get("key") else None


def save(p, link):
    os.makedirs(p.plugins, exist_ok=True)
    tmp = path(p) + ".new"
    if os.path.exists(tmp):
        os.unlink(tmp)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(link, f)
    os.replace(tmp, path(p))


def other(host):
    return "sbc" if host == "printer" else "printer"


# ---- signing -------------------------------------------------------------------

def sign(key, *parts):
    """The parts are length-prefixed, so no two different requests sign the same text."""
    mac = hmac.new(bytes.fromhex(key), digestmod=hashlib.sha256)
    for part in parts:
        data = part if isinstance(part, bytes) else str(part).encode()
        mac.update(b"%d:" % len(data) + data)
    return mac.hexdigest()


class Challenges:
    """One-time challenges; each is good for one request within CHALLENGE_LIFE."""

    def __init__(self, limit=256):
        self.lock, self.limit = threading.Lock(), limit
        self.given = collections.OrderedDict()

    def new(self):
        challenge = secrets.token_hex(16)
        with self.lock:
            self.given[challenge] = time.monotonic()
            while len(self.given) > self.limit:
                self.given.popitem(last=False)
        return challenge

    def take(self, challenge):
        with self.lock:
            when = self.given.pop(challenge, None)
        return when is not None and time.monotonic() - when < CHALLENGE_LIFE


def call(link, me, method, target, body=b"", ctype="application/json", timeout=20):
    """A signed request to the other machine: (status, content type, body)."""
    if not link or not link.get("address"):
        raise LinkError("not linked")
    where = "%s (%s)" % ("the SBC" if me == "printer" else "the printer", link["address"])
    conn = http.client.HTTPConnection(link["address"], link.get("port", PORT), timeout=min(timeout, 10))
    try:
        conn.request("GET", "/link/challenge")
        r = conn.getresponse()
        challenge = r.read(200).decode("ascii", "replace")
        if r.status != 200:
            raise LinkError("%s answered %d" % (where, r.status))
        conn.sock.settimeout(timeout)
        conn.request(method, target, body, {
            "Content-Type": ctype, "X-OC-From": me, "X-OC-Challenge": challenge,
            "X-OC-Sign": sign(link["key"], "request", me, method, target, challenge, ctype, body)})
        r = conn.getresponse()
        data = r.read(MAX_BODY + 1)
        got = r.getheader("Content-Type", "")
        wanted = sign(link["key"], "reply", other(me), challenge, r.status, got, data)
        if not hmac.compare_digest(wanted, r.getheader("X-OC-Sign", "")):
            raise LinkError("%s doesn't have the same key; link them again" % where)
        return r.status, got, data
    except (OSError, http.client.HTTPException) as e:
        raise LinkError("couldn't reach %s: %s" % (where, e or type(e).__name__))
    finally:
        conn.close()


def call_json(link, me, method, target, body=None, timeout=20):
    status, _, data = call(link, me, method, target, b"" if body is None else json.dumps(body).encode(),
                           timeout=timeout)
    try:
        answer = json.loads(data.decode())
    except ValueError:
        raise LinkError("the other machine sent something that isn't JSON")
    if status != 200:
        raise LinkError(answer.get("error", "error %d" % status))
    return answer


# ---- the server ------------------------------------------------------------------

def _memory():
    out = {}
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                name, _, rest = line.partition(":")
                if name in ("MemTotal", "MemAvailable"):
                    out[name] = int(rest.split()[0]) // 1024
    except (OSError, ValueError):
        pass
    return out


def machine(p, oc):
    memory = _memory()
    try:
        with open("/proc/uptime") as f:
            uptime = int(float(f.read().split()[0]))
    except (OSError, ValueError):
        uptime = None
    return {"host": p.host, "name": socket.gethostname(), "model": oc.printer_model(p), "uptime": uptime,
            "memory_mb": memory.get("MemTotal"), "memory_free_mb": memory.get("MemAvailable"),
            "disk_free_mb": shutil.disk_usage(p.plugins).free // (1024 * 1024), "moonraker": p.url}


def plugins(p, oc):
    disabled, out = set(oc.read_state(p)["disabled"]), []
    for root in oc.installed(p):
        try:
            m = oc.load_manifest(root)
        except oc.PluginError:
            continue
        out.append({"id": m["id"], "name": m["name"], "version": m["version"],
                    "enabled": m["id"] not in disabled, "link_port": m.get("link_port")})
    return out


def beep(data):
    """Sound the printer's buzzer through the tunnel bridge, which is the only one to drive it."""
    kind = "application/json"
    try:
        asked = json.loads(data.decode() or "{}")
        tone = [int(asked.get(name, default)) for name, default in
                (("duration", 300), ("frequency", 2500), ("level", 100))]
    except (ValueError, TypeError, AttributeError):
        return 400, {"error": "duration (ms), frequency (Hz) and level (0-100) are numbers"}, kind
    try:
        with socket.create_connection(("127.0.0.1", BEEP_PORT), timeout=4) as s:
            s.sendall(b"BEEP DURATION=%d FREQUENCY=%d LEVEL=%d\n" % tuple(tone))
            s.settimeout(4 + min(max(tone[0], 0), 30000) / 1000.)   # answers once the tone is over
            answer = s.makefile("rb").readline(256).decode("utf-8", "replace").strip()
    except OSError as e:
        return 502, {"error": "the tunnel bridge's buzzer didn't answer: %s" % e}, kind
    return (200, {"ok": True}, kind) if answer == "OK" else (502, {"error": answer or "no answer"}, kind)


def check_remote(argv, oc):
    """Why the other machine can't run this here, or None."""
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
        return "no command"
    if argv[0] not in REMOTE:
        return "oc-plugin %s can't be run from the other machine" % argv[0]
    words = [a for a in argv[1:] if not a.startswith("-")]
    if any(a == "--on" or a.startswith("--on=") for a in argv):
        return "--on can't be passed on"
    if argv[0] == "install" and not (len(argv) > 1 and oc.ID_RE.match(argv[1])):
        return "only plugins from the catalog can be installed from the other machine: oc-plugin install <id>"
    if argv[0] in ("start", "stop", "restart") and not words:
        return "say which plugin to %s" % argv[0]
    if argv[0] == "logs" and any(a.startswith("--f") or re.match(r"^-[a-z]*f", a) for a in argv[1:]):
        return "logs can't be followed from the other machine"
    return None


class Server(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, p, oc, address=("0.0.0.0", PORT)):
        self.p, self.oc = p, oc
        self.challenges = Challenges()
        self.saving, self.running = threading.Lock(), threading.Lock()
        HTTPServer.__init__(self, address, Handler)

    def link(self):
        return load(self.p)

    def met(self, address, port):
        """The other machine signed a request from this address: remember it, it may have a new one."""
        with self.saving:
            link = self.link()
            if link and (link.get("address"), link.get("port")) != (address, port):
                link.update(address=address, port=port)
                save(self.p, link)
        # Moonraker is on the SBC, so the plugins on the printer get its new address too
        url = "http://%s:%d" % (address, self.oc.MOONRAKER_PORT)
        if self.p.tunneled and self.oc._first_line(self.p.url_file) != url and self.oc.is_tunnel_moonraker(url):
            self.oc.save_url(self.p, url)

    def hello(self):
        return call_json(self.link(), self.p.host, "POST", "/link/hello", {"port": self.server_port})

    def keep_in_touch(self, every=HELLO_EVERY):
        """Tells the other side where this one is, and stops for a restart once the files are updated."""
        files = [os.path.abspath(__file__), os.path.abspath(self.oc.__file__)]
        stamp = [os.stat(f).st_mtime for f in files]
        while True:
            try:
                self.hello()
            except LinkError:
                pass
            time.sleep(every)
            try:
                changed = [os.stat(f).st_mtime for f in files] != stamp
            except OSError:
                continue            # being replaced right now
            if changed and self.running.acquire(False):
                print("updated, restarting")
                self.shutdown()
                return

    def run(self, argv):
        """(status, answer) of an oc-plugin command, one at a time."""
        why = check_remote(argv, self.oc)
        if why:
            return 403, {"error": why}
        if not self.running.acquire(False):
            return 409, {"error": "another command from the other machine is still running there"}
        try:
            env = dict(os.environ)
            for name in list(env):          # this server's own startup item settings
                if name.startswith("OC_ITEM_") or name in ("OC_MOONRAKER_URL", "OC_PLUGIN_ID", "OC_PLUGIN_DIR",
                                                           "OC_PLUGIN_DATA", "OC_LOG_MAX"):
                    del env[name]
            r = subprocess.run([sys.executable, os.path.abspath(self.oc.__file__)] + argv, env=env,
                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               universal_newlines=True, timeout=RUN_TIMEOUT)
            return 200, {"code": r.returncode, "output": r.stdout[-MAX_BODY // 4:]}
        except subprocess.TimeoutExpired:
            return 200, {"code": 1, "output": "error: it took too long and was stopped\n"}
        finally:
            self.running.release()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 60

    def log_message(self, *a):
        pass

    def reply(self, status, data, ctype="application/json", signed=None):
        if not isinstance(data, bytes):
            data = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        if signed:
            key, challenge = signed
            self.send_header("X-OC-Sign", sign(key, "reply", self.server.p.host, challenge, status, ctype, data))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def body(self):
        try:
            size = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            size = -1
        if not 0 <= size <= MAX_BODY or self.headers.get("Transfer-Encoding"):
            self.close_connection = True
            return None
        return self.rfile.read(size)

    def handle_any(self):
        if self.command == "GET" and self.path == "/link/challenge":
            return self.reply(200, self.server.challenges.new().encode(), "text/plain")
        if self.path.startswith("/link/"):
            return self.from_other()
        if self.path.startswith("/peer/"):
            return self.from_here()
        self.close_connection = True
        self.reply(404, {"error": "not found"})

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = handle_any

    def from_other(self):
        """A signed request from the other machine."""
        server, link, me = self.server, self.server.link(), self.server.p.host
        data = self.body()
        challenge, ctype = self.headers.get("X-OC-Challenge", ""), self.headers.get("Content-Type", "")
        if data is None:
            return self.reply(413, {"error": "too big"})
        fresh = server.challenges.take(challenge)
        if not link or not fresh or not hmac.compare_digest(
                sign(link["key"], "request", other(me), self.command, self.path, challenge, ctype, data),
                self.headers.get("X-OC-Sign", "")):
            self.close_connection = True
            return self.reply(403, {"error": "not signed with this link's key"})
        signed = (link["key"], challenge)
        try:
            status, answer, kind = self.answer(data, ctype)
        except Exception as e:
            status, answer, kind = 500, {"error": "%s: %s" % (type(e).__name__, e)}, "application/json"
        self.reply(status, answer, kind, signed)

    def answer(self, data, ctype):
        server, kind = self.server, "application/json"
        what = (self.command, self.path)
        if what == ("POST", "/link/hello"):
            port = json.loads(data.decode()).get("port")
            server.met(self.client_address[0], port if isinstance(port, int) and 0 < port < 65536 else PORT)
            return 200, machine(server.p, server.oc), kind
        if what == ("GET", "/link/status"):
            return 200, machine(server.p, server.oc), kind
        if what == ("GET", "/link/plugins"):
            return 200, plugins(server.p, server.oc), kind
        if what == ("POST", "/link/beep") and server.p.tunneled:
            return beep(data)
        if what == ("POST", "/link/run"):
            status, out = server.run(json.loads(data.decode()).get("argv"))
            return status, out, kind
        found = re.match(r"^/link/plugin/([a-z0-9][a-z0-9_-]{1,40})(/.*)$", self.path)
        if found:
            return self.to_plugin(found.group(1), found.group(2), data, ctype)
        return 404, {"error": "not found"}, kind

    def to_plugin(self, pid, target, data, ctype):
        """Pass a request on to a plugin's own web server on this machine."""
        kind = "application/json"
        here = [m for m in plugins(self.server.p, self.server.oc) if m["id"] == pid]
        where = "the SBC" if self.server.p.host == "sbc" else "the printer"
        if not here or not here[0]["enabled"]:
            return 404, {"error": "%s isn't installed and enabled on %s" % (pid, where)}, kind
        if not here[0]["link_port"]:
            return 404, {"error": "%s has no link_port in its manifest on %s" % (pid, where)}, kind
        conn = http.client.HTTPConnection("127.0.0.1", here[0]["link_port"], timeout=30)
        try:
            conn.request(self.command, target, data, {"Content-Type": ctype} if ctype else {})
            r = conn.getresponse()
            out = r.read(MAX_BODY + 1)
            if len(out) > MAX_BODY:
                return 502, {"error": "%s's answer is over %d MB" % (pid, MAX_BODY >> 20)}, kind
            return r.status, out, r.getheader("Content-Type", "application/octet-stream")
        except (OSError, http.client.HTTPException) as e:
            return 502, {"error": "%s didn't answer on %s: %s" % (pid, where, e)}, kind
        finally:
            conn.close()

    def from_here(self):
        """/peer/...: a program on this machine, usually a plugin, asking for the other one."""
        data = self.body()
        port = self.server.server_port
        # Not for web pages: a browser sends Origin, and a rebound name shows in Host
        if (self.client_address[0] != "127.0.0.1" or self.headers.get("Origin")
                or self.headers.get("Host") not in [h % port for h in LOCAL_HOSTS]):
            self.close_connection = True
            return self.reply(403, {"error": "only for programs on this machine, at 127.0.0.1"})
        if data is None:
            return self.reply(413, {"error": "too big"})
        target = "/link/" + self.path[len("/peer/"):]
        if not (self.command == "GET" and target in ("/link/status", "/link/plugins")
                or (self.command, target) == ("POST", "/link/beep")
                or target.startswith("/link/plugin/")):
            return self.reply(404, {"error": "not found"})
        try:
            status, ctype, out = call(self.server.link(), self.server.p.host, self.command, target, data,
                                      self.headers.get("Content-Type", ""), timeout=40)
        except LinkError as e:
            return self.reply(502, {"error": str(e)})
        self.reply(status, out, ctype)


def serve(p, oc):
    if not load(p):
        print("not linked, nothing to serve")
        return 0
    server = Server(p, oc)
    print("listening on port %d" % PORT)
    sys.stdout.flush()
    threading.Thread(target=server.keep_in_touch, daemon=True).start()
    server.serve_forever()
    return 0
