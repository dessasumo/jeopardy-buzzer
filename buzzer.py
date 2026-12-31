#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Quiz Buzzer - scoreboard and buzzers for a turn-based, Jeopardy-style quiz.

The host runs this program on a computer; teams join from their phones (same Wi-Fi)
through the browser, by scanning the QR code on the host screen. Nothing to install on the phones.

Rules: teams answer in turn (no buzzer). When the team whose turn it is answers wrong,
the buzzers open for all the other teams; the first to buzz gets the right to answer
and all the others are locked.

Run from source:  python3 buzzer.py            (only the Python standard library is needed)
Options:          --no-gui      run in the terminal, without the small control window
                  --no-browser  do not open the host screen automatically
"""
import json
import os
import queue
import secrets
import socket
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

# inside a packaged app (PyInstaller) the bundled files live in sys._MEIPASS
HERE = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
HOST_KEY = secrets.token_urlsafe(6)
MAX_TEAMS = 60
MAX_NAME = 24
COLORS = ["#e6194b", "#3cb44b", "#4363d8", "#f58231", "#911eb4", "#42d4f4",
          "#f032e6", "#bfef45", "#fabed4", "#469990", "#dcbeff", "#9a6324",
          "#ffe119", "#800000", "#aaffc3", "#808000", "#ffd8b1", "#a9a9a9"]

lock = threading.Lock()
teams = {}          # id -> team dict (insertion order = join order)
by_token = {}       # secret token -> team dict
removed_tokens = set()
subscribers = set() # one queue per open event stream
game = {"phase": "turn", "turn": None, "winner": None, "lockedOut": [], "buzzMs": None,
        "armedAt": 0.0, "seq": 0, "colorIdx": 0}
info = {"joinUrl": "", "urls": []}   # urls: every address phones might reach, best guess first


def snapshot():
    """Public state sent to every screen (never contains tokens)."""
    game["seq"] += 1
    return json.dumps({
        "seq": game["seq"],
        "phase": game["phase"],
        "turn": game["turn"],
        "winner": game["winner"],
        "lockedOut": game["lockedOut"],
        "buzzMs": game["buzzMs"],
        "teams": [{"id": t["id"], "name": t["name"], "score": t["score"],
                   "color": t["color"], "online": t["conns"] > 0}
                  for t in teams.values()],
    }, ensure_ascii=False)


def broadcast():
    """Call with `lock` held."""
    data = snapshot()
    for q in subscribers:
        q.put(data)


def eligible_exists():
    return any(t["id"] not in game["lockedOut"] for t in teams.values())


def do_join(body):
    name = " ".join(str(body.get("name", "")).split())[:MAX_NAME]
    token = str(body.get("token", ""))
    if token and token in removed_tokens:
        return 410, {"error": "הקבוצה הוסרה על ידי המנחה"}
    team = by_token.get(token)
    if team:
        return 200, {"id": team["id"], "token": token, "name": team["name"]}
    if not name:
        return 400, {"error": "יש להזין שם קבוצה"}
    if any(t["name"].casefold() == name.casefold() for t in teams.values()):
        return 409, {"error": "שם הקבוצה כבר תפוס – בחרו שם אחר"}
    if len(teams) >= MAX_TEAMS:
        return 409, {"error": "מספר הקבוצות המרבי הושג"}
    team = {"id": secrets.token_hex(4), "name": name, "score": 0, "conns": 0,
            "color": COLORS[game["colorIdx"] % len(COLORS)]}
    game["colorIdx"] += 1
    token = secrets.token_urlsafe(16)
    teams[team["id"]] = team
    by_token[token] = team
    if game["turn"] is None:
        game["turn"] = team["id"]
    broadcast()
    return 200, {"id": team["id"], "token": token, "name": team["name"]}


def do_buzz(body):
    team = by_token.get(str(body.get("token", "")))
    if not team:
        return 404, {"error": "קבוצה לא מוכרת"}
    if game["phase"] != "armed" or team["id"] in game["lockedOut"]:
        return 200, {"won": False}
    game["phase"] = "locked"
    game["winner"] = team["id"]
    game["buzzMs"] = int((time.monotonic() - game["armedAt"]) * 1000)
    broadcast()
    return 200, {"won": True}


def _points(body):
    try:
        return max(-100000, min(100000, int(body.get("points", 0))))
    except (TypeError, ValueError):
        return 0


def next_turn():
    """Pass the turn to the next team in join order and close the buzzers."""
    ids = list(teams)
    if not ids:
        game["turn"] = None
    elif game["turn"] in ids:
        game["turn"] = ids[(ids.index(game["turn"]) + 1) % len(ids)]
    else:
        game["turn"] = ids[0]
    game.update(phase="turn", winner=None, buzzMs=None, lockedOut=[])


def do_host(body):
    """
    Flow of one question:
      phase "turn"   - the team whose turn it is answers (no buzzer).
      phase "armed"  - that team was wrong: buzzers are open to all the other teams.
      phase "locked" - one team buzzed first and has the right to answer.
    """
    if not secrets.compare_digest(str(body.get("key", "")), HOST_KEY):
        return 403, {"error": "אין הרשאת מנחה"}
    action = body.get("action")
    phase = game["phase"]
    # the team that is answering right now
    answering = teams.get(game["turn"] if phase == "turn" else game["winner"]) if phase != "armed" else None

    def arm():
        game.update(phase="armed", winner=None, buzzMs=None, armedAt=time.monotonic())

    if action == "correct":
        if answering:
            answering["score"] += _points(body)
        next_turn()
    elif action == "wrong":
        if answering:
            if body.get("penalty"):
                answering["score"] -= _points(body)
            game["lockedOut"] = game["lockedOut"] + [answering["id"]]
        # after the turn team errs the buzzers always open; after a failed steal only if "reopen"
        if answering and (phase == "turn" or body.get("reopen")) and eligible_exists():
            arm()
        else:
            next_turn()
    elif action == "next":
        next_turn()
    elif action == "turn":
        tid = str(body.get("team", ""))
        if tid in teams:
            game.update(phase="turn", turn=tid, winner=None, buzzMs=None, lockedOut=[])
    elif action == "score":
        t = teams.get(str(body.get("team", "")))
        if t:
            t["score"] += _points(body)
    elif action == "zero":
        for t in teams.values():
            t["score"] = 0
    elif action == "remove":
        tid = str(body.get("team", ""))
        if tid in teams:
            if game["turn"] == tid or game["winner"] == tid:
                if game["turn"] != tid:
                    game.update(phase="turn", winner=None, buzzMs=None, lockedOut=[])
                else:
                    next_turn()
                    if game["turn"] == tid:
                        game["turn"] = None
            del teams[tid]
            for tok in [k for k, v in by_token.items() if v["id"] == tid]:
                removed_tokens.add(tok)
                del by_token[tok]
            game["lockedOut"] = [x for x in game["lockedOut"] if x != tid]
    else:
        return 400, {"error": "פעולה לא מוכרת"}
    broadcast()
    return 200, {"ok": True}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False)
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _file(self, name, ctype):
        with open(os.path.join(HERE, "static", name), "rb") as f:
            self._send(200, f.read(), ctype)

    def _is_host(self, q):
        return secrets.compare_digest((q.get("key") or [""])[0], HOST_KEY)

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        try:
            if u.path == "/":
                self._file("player.html", "text/html; charset=utf-8")
            elif u.path == "/host":
                if self._is_host(q):
                    self._file("host.html", "text/html; charset=utf-8")
                else:
                    self._send(403, "<meta charset=utf-8><body dir=rtl style='font-family:sans-serif;padding:2em'>"
                                    "מסך המנחה זמין רק בחלון התוכנה Quiz Buzzer.",
                               "text/html; charset=utf-8")
            elif u.path == "/qrcode.js":
                self._file("qrcode.js", "application/javascript; charset=utf-8")
            elif u.path == "/api/info":
                if self._is_host(q):
                    self._send(200, info)
                else:
                    self._send(403, {"error": "אין הרשאת מנחה"})
            elif u.path == "/events":
                self._events(q)
            else:
                self._send(404, {"error": "not found"})
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def do_POST(self):
        u = urlparse(self.path)
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n > 4096:
                return self._send(413, {"error": "too large"})
            try:
                body = json.loads(self.rfile.read(n) or b"{}")
                if not isinstance(body, dict):
                    raise ValueError
            except ValueError:
                return self._send(400, {"error": "bad json"})
            fn = {"/api/join": do_join, "/api/buzz": do_buzz, "/api/host": do_host}.get(u.path)
            if not fn:
                return self._send(404, {"error": "not found"})
            with lock:
                code, out = fn(body)
            self._send(code, out)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _events(self, q):
        """Server-Sent Events: pushes the full state to this screen on every change."""
        token = (q.get("token") or [""])[0]
        qu = queue.Queue()
        with lock:
            team = by_token.get(token)
            subscribers.add(qu)
            if team:
                team["conns"] += 1
                broadcast()            # also lands in our own queue
            else:
                qu.put(snapshot())
        self.connection.settimeout(20)
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            while True:
                try:
                    data = qu.get(timeout=4)
                    self.wfile.write(b"data: " + data.encode("utf-8") + b"\n\n")
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            with lock:
                subscribers.discard(qu)
                if team:
                    team["conns"] -= 1
                    if team["id"] in teams:
                        broadcast()


class Server(ThreadingHTTPServer):
    daemon_threads = True
    # on Windows this option would let a second copy of the app share the same port, so keep it off there
    allow_reuse_address = os.name != "nt"


VIRTUAL_IFACES = ("lo", "utun", "tun", "tap", "ppp", "ipsec", "bridge", "vmnet", "vnic", "vmenet",
                  "awdl", "llw", "anpi", "ap", "gif", "stf", "docker", "veth", "virbr", "br-", "zt", "tailscale", "wg")


def _run(cmd):
    import subprocess
    kw = {}
    if os.name == "nt":
        kw["creationflags"] = 0x08000000        # no console window flashing in the packaged app
    try:
        return subprocess.run(cmd, capture_output=True, timeout=5, **kw).stdout.decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError):
        return ""


def parse_ifconfig(text):
    """[(interface, ipv4)] from `ifconfig` output, skipping VPN / virtual-machine / loopback interfaces."""
    import re
    out, name, skip = [], "", True
    for line in text.splitlines():
        m = re.match(r"^([A-Za-z0-9_.\-]+):? ", line)
        if m and not line[0].isspace():
            name = m.group(1)
            skip = name.lower().startswith(VIRTUAL_IFACES) or "POINTOPOINT" in line or "LOOPBACK" in line
            continue
        m = re.match(r"^\s+inet (?:addr:)?(\d+\.\d+\.\d+\.\d+)", line)
        if m and not skip:
            out.append((name, m.group(1)))
    return out


def parse_ipconfig(text):
    """IPv4 addresses from Windows `ipconfig` output (works in any display language)."""
    import re
    ips = []
    for line in text.splitlines():
        m = re.search(r":\s*(\d+\.\d+\.\d+\.\d+)\s*(?:\(.*\))?\s*$", line)
        if m and ("IPv4" in line or "IP Address" in line):   # address lines only, not masks or gateways
            ips.append(m.group(1))
    return ips


def _route_ip(target):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((target, 1))                  # no packet is sent; just asks which interface would be used
        return s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()


def _usable(ip):
    return bool(ip) and not ip.startswith(("127.", "169.254.", "0."))


def _private(ip):
    p = ip.split(".")
    return ip.startswith(("10.", "192.168.")) or (p[0] == "172" and 16 <= int(p[1]) <= 31)


def lan_ips():
    """
    Addresses of this computer that phones on the same Wi-Fi can reach, most likely first.

    A computer often has several addresses (Wi-Fi, VPN, virtual machines). Asking only "which
    interface leads to the internet" can return a VPN or virtual address that phones cannot reach,
    so real network interfaces are listed first, and the remaining guesses are kept as alternatives.
    """
    default = _route_ip("8.8.8.8")
    real = []                                   # addresses on physical-looking interfaces
    if os.name == "nt":
        real = [("", ip) for ip in parse_ipconfig(_run(["ipconfig"]))]
    else:
        text = ""
        for cmd in ("/sbin/ifconfig", "ifconfig"):
            text = _run([cmd])
            if text:
                break
        real = parse_ifconfig(text)
    real = [(n, ip) for n, ip in real if _usable(ip)]

    def rank(item):
        name, ip = item
        return (0 if _private(ip) else 1,       # home / campus Wi-Fi and hotspots use private ranges
                0 if ip == default else 1,      # the interface that leads to the internet
                0 if name == "en0" else 1)      # Wi-Fi on most Macs
    ordered = [ip for _, ip in sorted(real, key=rank)]

    extras = [default]
    try:
        extras += socket.gethostbyname_ex(socket.gethostname())[2]
    except OSError:
        pass
    for ip in extras:
        if _usable(ip) and ip not in ordered:
            ordered.append(ip)
    seen, result = set(), []
    for ip in ordered:
        if ip not in seen:
            seen.add(ip)
            result.append(ip)
    return result or ["127.0.0.1"]


def control_window(server, host_url):
    """Small window: shows the join address, opens the host screen, and stops the server when closed."""
    import tkinter as tk
    root = tk.Tk()
    root.title("Quiz Buzzer")
    root.resizable(False, False)
    pad = {"padx": 24, "pady": 6}
    tk.Label(root, text="Quiz Buzzer is running", font=("Helvetica", 18, "bold")).pack(padx=24, pady=(20, 6))
    tk.Label(root, text="Teams join from their phones (same Wi-Fi) at:").pack(**pad)
    url = tk.Entry(root, justify="center", font=("Helvetica", 16), width=28, relief="flat")
    url.insert(0, info["joinUrl"])
    url.configure(state="readonly")
    url.pack(**pad)
    if len(info["urls"]) > 1:
        tk.Label(root, text="If phones cannot open it, try:  " + "   ".join(info["urls"][1:]), fg="#666").pack(**pad)
    if info["joinUrl"].startswith("http://127."):
        tk.Label(root, text="No network found - connect to Wi-Fi and restart.", fg="#c00").pack(**pad)
    tk.Button(root, text="Open host screen", font=("Helvetica", 14),
              command=lambda: webbrowser.open(host_url)).pack(padx=24, pady=(12, 6))
    tk.Button(root, text="Quit", command=root.destroy).pack(**pad)
    tk.Label(root, text="Closing this window ends the game and clears the scores.", fg="#666").pack(padx=24, pady=(6, 18))
    root.mainloop()


def native_window(host_url, selftest=None):
    """
    Show the host screen in the app's own window (needs the `pywebview` package, which the
    packaged apps include). Returns True when the window was shown and has been closed.
    With `selftest`, loads the page, writes "OK <page title>" to that file and closes (used by the build).
    """
    import webview                              # ImportError -> caller falls back to the browser

    class Api:
        def toggle_fullscreen(self):
            window.toggle_fullscreen()

    window = webview.create_window("Quiz Buzzer", host_url + "&app=1", js_api=Api(),
                                   width=1280, height=860, min_size=(900, 600))

    def run_selftest():
        result = "FAIL page did not load"
        try:
            window.events.loaded.wait(40)
            deadline = time.time() + 40         # the first "loaded" can be a blank page: wait for the host screen
            while time.time() < deadline:
                title = window.evaluate_js("document.getElementById('count') ? document.title : ''")
                if title:
                    result = "OK %s | teams=%s" % (title, window.evaluate_js("document.getElementById('count').textContent"))
                    break
                result = "FAIL host screen not shown, page is %r" % (window.evaluate_js("location.href"),)
                time.sleep(1)
        except Exception as e:
            result = "FAIL %r" % (e,)
        with open(selftest, "w", encoding="utf-8") as f:
            f.write(result)
        window.destroy()

    if selftest:
        webview.start(run_selftest)
    else:
        webview.start()
    return True


def main():
    if sys.stdout is None:                      # windowed app: there is no console to print to
        sys.stdout = sys.stderr = open(os.devnull, "w")
    server = None
    port = None
    for port in range(8000, 8020):
        try:
            server = Server(("0.0.0.0", port), Handler)
            break
        except OSError:
            continue
    if server is None:
        sys.exit("Could not open a port between 8000 and 8019.")
    ips = lan_ips()
    ip = ips[0]
    info["urls"] = ["http://%s:%d/" % (x, port) for x in ips]
    info["joinUrl"] = info["urls"][0]
    host_url = "http://127.0.0.1:%d/host?key=%s" % (port, HOST_KEY)
    print("=" * 60)
    print(" Quiz Buzzer is running")
    print(" Teams join (same Wi-Fi):  " + info["joinUrl"])
    for alt in info["urls"][1:]:
        print("   if that does not open, try: " + alt)
    print(" Host screen (this computer): " + host_url)
    if ip.startswith("127."):
        print(" WARNING: no network found - connect to Wi-Fi and restart.")
    print(" Stop: close the Quiz Buzzer window, or press Ctrl+C here")
    print("=" * 60, flush=True)
    args = sys.argv[1:]
    selftest = args[args.index("--selftest") + 1] if "--selftest" in args else None
    open_browser = "--no-browser" not in args

    if "--no-gui" in args:
        if open_browser and "--browser" in args:
            threading.Timer(0.6, lambda: webbrowser.open(host_url)).start()
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("\nStopped.")
        return

    threading.Thread(target=server.serve_forever, daemon=True).start()

    # 1. the host screen in the app's own window
    if "--browser" not in args:
        try:
            if native_window(host_url, selftest):
                return
        except Exception as e:                  # no web-view on this computer: fall back to the browser
            print(" Could not open the app window (%s); using the browser instead." % e, flush=True)
        if selftest:
            sys.exit("selftest: the app window did not open")

    # 2. fallback: the host screen in the default browser, plus a small control window
    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(host_url)).start()
    try:
        import tkinter
        try:
            control_window(server, host_url)
            return
        except tkinter.TclError:
            pass
    except ImportError:
        pass
    try:                                        # 3. no display at all: keep serving from the terminal
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
