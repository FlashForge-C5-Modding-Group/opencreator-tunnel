# The link between the printer and its SBC, whichever of them runs Klipper: the same small HTTP server on both, so
# oc-plugin and the plugins on either one can use the other. Documented on the OpenCreator
# docs site, "Linking the SBC and the printer".
#
# They link by themselves: the USB cable between them has a token in its serial number, new at every
# boot of the SBC, and whoever can prove to know it agrees on a key over the network (pair). Or by
# hand, with the key `oc-plugin link` shows. Until then every request is refused. Requests and
# replies are signed with the key, which itself never crosses the network. A request signs a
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
import shutil
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn

import oc_config
import oc_pair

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
SCREENS = ("happy", "helix", "grumpy")
SWITCHSCREEN = "/usr/data/opencreator/startup/commands/oc-switchscreen"
ADDRESS_RE = re.compile(r"^[A-Za-z0-9.-]+$")
# The SBC's gadget script (pi/c5-tunnel-gadget.sh) leaves the token here, and "c5tunnel-<token>" on the cable
TOKEN_FILE = "/run/c5-tunnel-pair"
TOKEN_RE = re.compile(r"^[0-9a-f]{32}$")
SEARCH_MOST = 30            # minutes between two looks for the SBC on the network
# RFC 3526, group 14: 2048 bits
PRIME = int("FFFFFFFFFFFFFFFFC90FDAA22168C234C4C6628B80DC1CD129024E088A67CC74020BBEA63B139B22514A08798E3404DD"
            "EF9519B3CD3A431B302B0A6DF25F14374FE1356D6D51C245E485B576625E7EC6F44C42E9A637ED6B0BFF5CB6F406B7ED"
            "EE386BFB5A899FA5AE9F24117C4B1FE649286651ECE45B3DC2007CB8A163BF0598DA48361C55D39A69163FA8FD24CF5F"
            "83655D23DCA3AD961C62F356208552BB9ED529077096966D670C354E4ABC9804F1746C08CA18217C32905E462E36CE3B"
            "E39E772C180E86039B2783A2EC07A28FB5C55DF06F4C52C9DE2BCBF6955817183995497CEA956AE515D2261898FA0510"
            "15728E5A8AACAA68FFFFFFFFFFFFFFFF", 16)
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


def turned_off(p):
    """oc-plugin link --remove: they don't link by themselves again."""
    try:
        with open(path(p)) as f:
            return bool(json.load(f).get("off"))
    except (OSError, ValueError, AttributeError):
        return False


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
        challenge = os.urandom(16).hex()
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


# ---- linking over the USB cable ----------------------------------------------------

def token(p):
    """What only the two ends of the cable know, or None."""
    if p.host == "sbc":
        try:
            with open(os.environ.get("OC_TOKEN_FILE", TOKEN_FILE)) as f:
                found = f.read().strip()
        except OSError:
            return None
    else:
        found = (oc_pair.gadget() or "").partition("-")[2]
    return found if TOKEN_RE.match(found) else None


def _secret():
    mine = int.from_bytes(os.urandom(32), "big") | 1 << 255
    return mine, "%x" % pow(2, mine, PRIME)


def _agree(mine, public):
    """The key both ends get to, from what the other one sent."""
    if not isinstance(public, str) or not re.match(r"^[0-9a-f]{1,512}$", public):
        raise LinkError("that is no answer to linking")
    other_public = int(public, 16)
    if not 1 < other_public < PRIME - 1:
        raise LinkError("that is no answer to linking")
    return hashlib.sha256(b"oc-link" + pow(other_public, mine, PRIME).to_bytes(256, "big")).hexdigest()[:32]


def pair(shared, address, my_port, port=None):
    """On the printer: agree on a key with the SBC at address. The link, or a LinkError."""
    conn = http.client.HTTPConnection(address, port or PORT, timeout=5)
    try:
        conn.request("GET", "/link/challenge")
        r = conn.getresponse()
        challenge = r.read(200).decode("ascii", "replace")
        if r.status != 200:
            raise LinkError("%s answered %d" % (address, r.status))
        mine, public = _secret()
        conn.sock.settimeout(20)
        conn.request("POST", "/link/pair", json.dumps({
            "challenge": challenge, "public": public, "port": my_port,
            "proof": sign(shared, "pair", challenge, public, my_port)}), {"Content-Type": "application/json"})
        r = conn.getresponse()
        answer = json.loads(r.read(4096).decode())
        if r.status != 200:
            raise LinkError(answer.get("error", "error %d" % r.status))
        if not hmac.compare_digest(sign(shared, "paired", challenge, answer["public"], public), answer["proof"]):
            raise LinkError("%s isn't at the other end of the cable" % address)
        return {"key": _agree(mine, answer["public"]), "address": address, "port": port or PORT}
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError, AttributeError) as e:
        raise LinkError("couldn't link with %s: %s" % (address, e or type(e).__name__))
    finally:
        conn.close()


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


def machine(p, oc, address):
    """This machine, for the other one, which reaches it at address."""
    memory = _memory()
    try:
        with open("/proc/uptime") as f:
            uptime = int(float(f.read().split()[0]))
    except (OSError, ValueError):
        uptime = None
    out = {"host": p.host, "name": socket.gethostname(), "model": oc.printer_model(p), "uptime": uptime,
           "memory_mb": memory.get("MemTotal"), "memory_free_mb": memory.get("MemAvailable"),
           "disk_free_mb": shutil.disk_usage(p.plugins).free // (1024 * 1024), "moonraker": re.sub(r"//(127\.0\.0\.1|localhost)\b", "//" + address, p.url),
           "klipper": not p.tunneled if p.host == "printer" else not oc_pair.klipper_away(p)}
    if p.host == "printer":
        out.update(leaving=oc_pair.leaving(p), settings_newer=oc_pair.settings_newer(p),
                   restart=oc_pair.restart_needed(), stock_totals=oc_pair.stock_totals())
    return out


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


def beep(p, data):
    """Sound the printer's buzzer through what drives it: Klipper, or the tunnel bridge."""
    kind = "application/json"
    try:
        asked = json.loads(data.decode() or "{}")
        tone = [int(asked.get(name, default)) for name, default in
                (("duration", 300), ("frequency", 2500), ("level", 100))]
    except (ValueError, TypeError, AttributeError):
        return 400, {"error": "duration (ms), frequency (Hz) and level (0-100) are numbers"}, kind
    if not p.tunneled:
        try:
            oc_pair._post(p, "/printer/gcode/script", {
                "script": "C5_BUZZER DURATION=%d FREQUENCY=%d LEVEL=%d" % tuple(tone)},
                timeout=4 + min(max(tone[0], 0), 30000) / 1000.)
        except (OSError, ValueError, KeyError) as e:
            return 502, {"error": "Klipper didn't sound the buzzer: %s" % e}, kind
        return 200, {"ok": True}, kind
    try:
        with socket.create_connection(("127.0.0.1", BEEP_PORT), timeout=4) as s:
            s.sendall(b"BEEP DURATION=%d FREQUENCY=%d LEVEL=%d\n" % tuple(tone))
            s.settimeout(4 + min(max(tone[0], 0), 30000) / 1000.)   # answers once the tone is over
            answer = s.makefile("rb").readline(256).decode("utf-8", "replace").strip()
    except OSError as e:
        return 502, {"error": "the tunnel bridge's buzzer didn't answer: %s" % e}, kind
    return (200, {"ok": True}, kind) if answer == "OK" else (502, {"error": answer or "no answer"}, kind)


def switch_screen(name):
    """The printer's oc-switchscreen: (exit code, output)."""
    r = subprocess.run(["sh", os.environ.get("OC_SWITCHSCREEN") or SWITCHSCREEN, name], stdin=subprocess.DEVNULL,
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True, timeout=RUN_TIMEOUT)
    return r.returncode, r.stdout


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
        self.update = oc_pair.PrinterUpdate(p, self.running)
        self.search_at, self.search_wait = 0., 1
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
        if self.p.tunneled:
            oc_pair.point_screens(self.p, address)

    def hello(self):
        return call_json(self.link(), self.p.host, "POST", "/link/hello", {"port": self.server_port})

    def follower(self):
        """Copies the SBC's settings to the printer; the printer has no part in it but to take them."""
        def say(text):
            self.oc.say(self.p, text)
        return oc_config.Follower(self.p, lambda given: call_json(
            self.link(), self.p.host, "POST", "/link/config", {"given": given}, timeout=60),
            lambda: self.oc.tunnel_seen(self.p), lambda: self.oc.print_state(self.p) in ("printing", "paused", None), say)

    def keep_in_touch(self, every=HELLO_EVERY):
        """Tells the other side where this one is, does what follows from its answer, and stops for a
        restart once the files are updated."""
        files = [os.path.abspath(m.__file__) for m in (sys.modules[__name__], self.oc, oc_config, oc_pair)]
        commit = oc_pair.own_commit() if self.p.host == "sbc" else None     # an update restarts this
        follower = self.follower() if self.p.host == "sbc" else None
        stamp = [os.stat(f).st_mtime for f in files]
        while True:
            there = None
            try:
                there = self.hello()
            except LinkError:
                if self.p.tunneled or self.p.host == "printer" and time.monotonic() >= self.search_at \
                        and self.oc.print_state(self.p) not in ("printing", "paused", None):
                    self.look_for_sbc()
            except Exception as e:
                print("%s: %s" % (type(e).__name__, e))
            if there and follower:
                self.tend(there, follower, commit)
            sys.stdout.flush()
            time.sleep(every)
            try:
                changed = [os.stat(f).st_mtime for f in files] != stamp
            except OSError:
                continue            # being replaced right now
            if changed and self.running.acquire(False):
                print("updated, restarting")
                self.shutdown()
                return

    def tend(self, there, follower, commit):
        """On the SBC, with the printer's answer: what keeps the two one machine."""
        if there.get("leaving"):
            return

        def ask(method, target, body=None):
            return call_json(self.link(), self.p.host, method, target, body, timeout=60)
        ready = False
        for what, do in (("Klipper", lambda: oc_pair.come_back(self.p, self.oc, ask, there)),
                         ("settings", follower.look),
                         ("camera", lambda: oc_pair.add_camera(self.p, self.oc, self.link()["address"])),
                         ("update", lambda: oc_pair.update_printer(self.p, self.oc, ask, commit)),
                         ("restart", lambda: oc_pair.note_printer(self.p, there))):
            if what == "settings" and not ready:
                continue                # the printer's are newer
            try:
                done = do()
                ready = done if what == "Klipper" else ready
            except LinkError:
                pass                    # it left, or its OpenCreator doesn't know this yet
            except Exception as e:      # a config it can't read must not end the link
                print("%s: %s: %s" % (what, type(e).__name__, e))

    def look_for_sbc(self):
        """On the printer, without a link that works: the SBC that has the same key, at another address
        by now, or the one at the other end of the cable."""
        shared, known = token(self.p), self.link() or {}
        if not (shared or known.get("address")) or turned_off(self.p) or time.monotonic() < self.search_at:
            return False
        first = re.match(r"https?://([^/:]+)", self.oc._first_line(self.p.url_file))
        seen = set()
        for found in (lambda: [first.group(1)] if first else [],
                      lambda: [re.match(r"https?://([^/:]+)", url).group(1) for url, _ in self.oc.find_tunnels()]):
            for address in found():
                if address in seen:
                    continue
                seen.add(address)
                if known.get("address") and self.same_key(known, address):
                    print("found the SBC again at %s" % address)
                    self.search_wait = 1
                    return True
                if not shared:
                    continue
                try:
                    link = pair(shared, address, self.server_port)
                except LinkError as e:
                    print(e)
                    continue
                with self.saving:
                    save(self.p, link)
                print("linked with the SBC at %s" % address)
                self.search_wait = 1
                self.met(address, link["port"])
                return True
        self.search_at = time.monotonic() + self.search_wait * 60 - 5
        self.search_wait = min(self.search_wait * 2, SEARCH_MOST)
        return False

    def same_key(self, link, address):
        """Is the machine this printer was linked with at address now? Then the link goes on there."""
        port = link.get("port") or PORT
        try:
            call_json(dict(link, address=address, port=port), self.p.host, "GET", "/link/status", timeout=8)
        except LinkError:
            return False
        self.met(address, port)
        return True

    def paired(self, data, address):
        """On the SBC: the printer at the other end of the cable wants to link. (status, answer)"""
        refused = 403, {"error": "that is not the printer on this SBC's USB cable"}
        shared = token(self.p) if self.p.host == "sbc" and not turned_off(self.p) else None
        try:
            asked = json.loads(data.decode())
            challenge, public, port = asked["challenge"], asked["public"], asked["port"]
            proof = asked["proof"]
        except (ValueError, KeyError, TypeError):
            return 400, {"error": "not a request to link"}
        fresh = isinstance(challenge, str) and self.challenges.take(challenge)
        if not shared or not fresh or not isinstance(proof, str) or not isinstance(port, int) \
                or not hmac.compare_digest(sign(shared, "pair", challenge, public, port).encode(), proof.encode()):
            return refused
        mine, answer = _secret()
        try:
            key = _agree(mine, public)
        except LinkError:
            return refused
        with self.saving:
            save(self.p, {"key": key, "address": address, "port": port})
        print("linked with the printer at %s" % address)
        sys.stdout.flush()
        return 200, {"public": answer, "proof": sign(shared, "paired", challenge, answer, public)}

    def move(self):
        """The printer runs Klipper itself after a restart that starts now."""
        why = oc_pair.why_not_printer()
        if why:
            return 409, {"error": why}
        if not self.running.acquire(False):
            return 409, {"error": "the printer is busy with an update or another command; try again in a few minutes"}
        try:
            oc_pair.move(self.p, "printer")
        except OSError as e:
            self.running.release()
            return 500, {"error": "the printer couldn't change over: %s" % e}
        return 200, {"ok": True}                # still busy: until the restart nothing else begins

    def take_away(self):
        """On the SBC: the printer is about to run Klipper itself."""
        if self.oc.print_state(self.p) in ("printing", "paused"):
            return 409, {"error": "a print is running"}
        oc_pair.away(self.p, True)
        threading.Timer(1, oc_pair.service, (self.p, self.oc, "stop")).start()
        return 200, {"ok": True}

    def screen(self, name):
        if name not in SCREENS + ("status",):
            return 400, {"error": "screen is %s or status" % ", ".join(SCREENS)}
        if not self.running.acquire(False):
            return 409, {"error": "another command from the other machine is still running there"}
        try:
            code, output = switch_screen(name)
            return 200, {"code": code, "output": output}
        except subprocess.TimeoutExpired:
            return 200, {"code": 1, "output": "error: it took too long and was stopped\n"}
        finally:
            self.running.release()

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
        if self.command == "POST" and self.path == "/link/pair":
            data = self.body()
            if data is None or len(data) > 4096:
                self.close_connection = True
                return self.reply(413, {"error": "too big"})
            return self.reply(*self.server.paired(data, self.client_address[0]))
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
        if what in (("POST", "/link/hello"), ("GET", "/link/status")):
            return 200, machine(server.p, server.oc, self.connection.getsockname()[0]), kind
        if what == ("GET", "/link/plugins"):
            return 200, plugins(server.p, server.oc), kind
        if what == ("POST", "/link/beep") and server.p.host == "printer":
            return beep(server.p, data)
        if what == ("GET", "/link/config"):
            return 200, oc_config.gather(server.p), kind
        if what == ("POST", "/link/config") and server.p.tunneled:
            asked = json.loads(data.decode())
            with server.saving:
                return 200, oc_config.apply(server.p, asked["given"], asked.get("sure") is True), kind
        if what == ("POST", "/link/screen") and server.p.host == "printer":
            status, out = server.screen(json.loads(data.decode()).get("screen"))
            return status, out, kind
        if server.p.tunneled and self.path in ("/link/update", "/link/move", "/link/settings-taken"):
            if what == ("GET", "/link/update"):
                return 200, server.update.state(), kind
            if what == ("POST", "/link/update"):
                return server.update.start(json.loads(data.decode()).get("for")) + (kind,)
            if what == ("GET", "/link/move"):
                return 200, {"why": oc_pair.why_not_printer()}, kind
            if what == ("POST", "/link/move"):
                return server.move() + (kind,)
            if what == ("POST", "/link/settings-taken"):
                oc_pair.settings_taken(server.p)
                return 200, {"ok": True}, kind
        if server.p.host == "printer" and self.path in ("/link/config", "/link/move"):
            return 409, {"error": "the printer runs Klipper itself now, so its own settings count"}, kind
        if what == ("POST", "/link/away") and server.p.host == "sbc":
            return server.take_away() + (kind,)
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
        if not (self.command == "GET" and target in ("/link/status", "/link/plugins", "/link/config")
                or self.command == "POST" and target in ("/link/beep", "/link/screen")
                or target.startswith("/link/plugin/")):
            return self.reply(404, {"error": "not found"})
        try:
            status, ctype, out = call(self.server.link(), self.server.p.host, self.command, target, data,
                                      self.headers.get("Content-Type", ""), timeout=40)
        except LinkError as e:
            return self.reply(502, {"error": str(e)})
        self.reply(status, out, ctype)


def serve(p, oc):
    server = Server(p, oc)
    print("listening on port %d" % PORT)
    sys.stdout.flush()
    threading.Thread(target=server.keep_in_touch, daemon=True).start()
    server.serve_forever()
    return 0
