#!/usr/bin/env python3
"""Query Quest offline launcher.

Runs the game on this computer only (http://127.0.0.1), using Python's
built-in SQLite. No internet and no installs needed beyond Python 3.
Progress is saved to save.json next to this file.
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import urllib.request
import socket
import sqlite3
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
PAGE = os.path.join(HERE, "QueryQuest.html")
SAVE = os.path.join(HERE, "save.json")
LOCK = threading.Lock()
DB = {"conn": None}
QUERY_SECONDS = 5
CONFIG = os.path.join(HERE, "update.json")
BACKUPS = os.path.join(HERE, "backups")
UPDATABLE = ("QueryQuest.html", "server.py")
STATUS = {"updated": False}


# ---------------------------------------------------------------- updates
def local_version():
    try:
        with open(PAGE, "r", encoding="utf-8") as f:
            m = re.search(r"const APP_VERSION='([0-9.]+)'", f.read())
        return m.group(1) if m else "0.0.0"
    except OSError:
        return "0.0.0"


def vtuple(v):
    return tuple(int(x) for x in re.findall(r"\d+", str(v))[:3]) or (0,)


def fetch(url, timeout=6):
    """Download bytes. Falls back to curl when Python's certificates are missing."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "QueryQuest", "Cache-Control": "no-cache"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read()
    except Exception as first:
        curl = shutil.which("curl")
        if not curl:
            raise first
        out = subprocess.run([curl, "-fsSL", "--max-time", str(timeout * 3), url],
                             capture_output=True, timeout=timeout * 4)
        if out.returncode != 0:
            raise first
        return out.stdout


def manifest_url():
    try:
        with open(CONFIG, "r", encoding="utf-8") as f:
            url = json.load(f).get("manifest", "")
    except (OSError, ValueError):
        return ""
    if not url.startswith("https://") or "YOUR-GITHUB-USERNAME" in url:
        return ""
    return url


def check_update():
    """Install a newer version if one is published. Never breaks the game."""
    url = manifest_url()
    if not url:
        return {"updated": False, "error": "not configured"}
    try:
        man = json.loads(fetch(url + ("&" if "?" in url else "?") + "t=%d" % time.time()))
        cur, new = local_version(), str(man.get("version", "0"))
        if vtuple(new) <= vtuple(cur):
            return {"updated": False, "current": cur}
        base = url.rsplit("/", 1)[0] + "/"
        staged = {}
        for name, info in (man.get("files") or {}).items():
            if name not in UPDATABLE:
                continue
            data = fetch(info.get("url") or base + name, timeout=20)
            if hashlib.sha256(data).hexdigest() != info.get("sha256"):
                return {"updated": False, "error": "download check failed for " + name}
            staged[name] = data
        if "QueryQuest.html" not in staged:
            return {"updated": False, "error": "update is missing the game file"}
        dest = os.path.join(BACKUPS, "v" + cur)
        os.makedirs(dest, exist_ok=True)
        for name, data in staged.items():
            path = os.path.join(HERE, name)
            if os.path.exists(path):
                shutil.copy2(path, os.path.join(dest, name))
            with open(path + ".new", "wb") as f:
                f.write(data)
            os.replace(path + ".new", path)
        return {"updated": True, "from": cur, "to": new, "notes": str(man.get("notes", ""))[:300]}
    except Exception as e:  # offline, server down, bad JSON: just play
        return {"updated": False, "error": str(e)[:200]}



def fresh_db(script):
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.executescript(script)
    return conn


def split_statements(sql):
    """Split text into complete SQL statements using SQLite's own rules."""
    out, start = [], 0
    for i, ch in enumerate(sql):
        if ch == ";" and sqlite3.complete_statement(sql[start:i + 1]):
            out.append(sql[start:i + 1].strip())
            start = i + 1
    if sql[start:].strip():
        out.append(sql[start:].strip())
    return [s for s in out if s.strip().rstrip(";").strip()]


def run_sql(sql):
    conn = DB["conn"]
    if conn is None:
        return {"error": "The game database isn't ready yet. Refresh the page."}
    deadline = time.time() + QUERY_SECONDS
    conn.set_progress_handler(lambda: 1 if time.time() > deadline else 0, 10000)
    results = []
    try:
        for stmt in split_statements(sql):
            cur = conn.execute(stmt)
            if cur.description:
                cols = [d[0] for d in cur.description]
                rows = [list(r) for r in cur.fetchmany(5000)]
                results.append({"columns": cols, "values": rows})
        conn.commit()
        return {"results": results}
    except sqlite3.OperationalError as e:
        msg = str(e)
        if msg == "interrupted":
            msg = "That query ran for more than %d seconds, so it was stopped." % QUERY_SECONDS
        return {"error": msg}
    except sqlite3.Error as e:
        return {"error": str(e)}
    finally:
        conn.set_progress_handler(None, 0)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _local_only(self):
        host = (self.headers.get("Host") or "").split(":")[0]
        if host not in ("127.0.0.1", "localhost"):
            self._send(403, {"error": "local only"})
            return False
        return True

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 2_000_000:
            raise ValueError("too large")
        return json.loads(self.rfile.read(n) or b"{}")

    def do_GET(self):
        if not self._local_only():
            return
        path = self.path.split("?")[0]
        if path in ("/", "/index.html", "/QueryQuest.html"):
            with open(PAGE, "rb") as f:
                self._send(200, f.read(), "text/html; charset=utf-8")
        elif path == "/api/update-status":
            self._send(200, STATUS)
        elif path == "/api/ping":
            self._send(200, {"app": "query-quest"})
        elif path == "/api/save":
            try:
                with open(SAVE, "r", encoding="utf-8") as f:
                    self._send(200, json.load(f))
            except (OSError, ValueError):
                self._send(200, {})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        if not self._local_only():
            return
        path = self.path.split("?")[0]
        try:
            body = self._body()
        except ValueError:
            return self._send(400, {"error": "bad request"})
        if path == "/api/init":
            with LOCK:
                try:
                    DB["conn"] = fresh_db(body.get("sql", ""))
                    self._send(200, {"ok": True})
                except sqlite3.Error as e:
                    self._send(500, {"error": str(e)})
        elif path == "/api/sql":
            with LOCK:
                self._send(200, run_sql(str(body.get("sql", ""))))
        elif path == "/api/check-update":
            result = check_update()
            if result.get("updated"):
                STATUS.update(result)
            self._send(200, result)
        elif path == "/api/save":
            tmp = SAVE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(body, f, indent=2)
            os.replace(tmp, SAVE)
            self._send(200, {"ok": True})
        else:
            self._send(404, {"error": "not found"})


def free_port(start=8765):
    for port in range(start, start + 50):
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    return 0


def main():
    if not os.path.exists(PAGE):
        print("Can't find QueryQuest.html next to this file.")
        sys.exit(1)
    print("")
    print("  Query Quest v%s" % local_version())
    if manifest_url():
        print("  Checking for updates...")
        result = check_update()
        STATUS.update(result)
        if result.get("updated"):
            print("  Updated to v%s! %s" % (result["to"], result.get("notes", "")))
        elif result.get("error"):
            print("  Couldn't check for updates (offline?). Playing the current version.")
        else:
            print("  You're on the latest version.")
    port = free_port()
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    url = "http://127.0.0.1:%d/" % server.server_address[1]
    print("")
    print("  Query Quest is running at " + url)
    print("  Playing fully offline. Progress saves to save.json in this folder.")
    print("  Keep this window open while you play. Close it to quit.")
    print("")
    threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n  Saved. See you tomorrow. Georgia will be waiting.")


if __name__ == "__main__":
    main()
