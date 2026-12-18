#!/usr/bin/env python3
"""Dashboard untuk agent self-healing (Python standar, tanpa library tambahan).

Membaca agent_state.json dan approvals.json. POST /approve dan /dismiss
menulis approvals.json dengan file lock yang sama dengan agent.py.
Default listen di 127.0.0.1:8501 (hanya lokal); set DASHBOARD_HOST=0.0.0.0
hanya jika memang perlu diakses dari perangkat lain di LAN.
"""
import json
import os
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(BASE, "agent_state.json")
APPROVALS_FILE = os.path.join(BASE, "approvals.json")
HTML_FILE = os.path.join(BASE, "dashboard.html")
HOST = os.environ.get("DASHBOARD_HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "8501"))


def acquire_lock(path, timeout=2.0, stale_s=10.0):
    start = time.time()
    while True:
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.close(fd)
            return True
        except FileExistsError:
            try:
                if time.time() - os.path.getmtime(path) > stale_s:
                    os.remove(path)
                    continue
            except OSError:
                pass
            if time.time() - start > timeout:
                return False
            time.sleep(0.02)
        except OSError:
            return False


def release_lock(path):
    try:
        os.remove(path)
    except OSError:
        pass


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {
            "status": "MEMUAT",
            "latency_ms": None,
            "pps": 0,
            "active_path": "-",
            "confidence": 0,
            "diagnosis": "Menunggu agent mulai...",
            "recommended_action": "NONE",
            "pending_approval": None,
            "pending_approvals": [],
            "link_status": {},
            "incidents": [],
            "active_actions": [],
            "history": [],
            "events": [],
        }


def load_approvals():
    try:
        with open(APPROVALS_FILE) as f:
            data = json.load(f)
        if not isinstance(data, dict):
            data = {"approvals": []}
        data.setdefault("approvals", [])
        return data
    except Exception:
        return {"approvals": []}


def save_approvals(data):
    tmp = APPROVALS_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, APPROVALS_FILE)


def find_approval(data, approval_id):
    for item in data.get("approvals", []):
        if item.get("id") == approval_id or item.get("incident_id") == approval_id:
            return item
    return None


def make_approval_from_state(state, approval_id):
    """Buat entri approval dari state hanya bila id memang sedang menunggu.

    Mengembalikan None untuk id yang tidak dikenal / tidak menunggu approval,
    supaya POST /approve tidak bisa membuat approval untuk aksi sembarang.
    """
    pending_list = state.get("pending_approvals") or []
    pending = next(
        (p for p in pending_list if isinstance(p, dict) and p.get("id") == approval_id),
        None,
    )
    if pending is None:
        single = state.get("pending_approval") or {}
        if isinstance(single, dict) and single.get("id") == approval_id:
            pending = single
    incidents = state.get("incidents") or []
    inc = next((i for i in incidents if i.get("id") == approval_id), None)
    if pending is None and not (inc and inc.get("status") == "MENUNGGU_APPROVAL"):
        return None
    pending = pending or {}
    action = pending.get("action") or (inc or {}).get("aksi") or "NONE"
    params = pending.get("params") or {}
    now = time.time()
    # Pakai batas waktu dari agent bila ada, supaya dashboard tidak
    # memperpanjang approval yang sebenarnya sudah hampir kedaluwarsa.
    expires_at = pending.get("expires_at") or (now + 15)
    return {
        "id": approval_id,
        "incident_id": approval_id,
        "action": action,
        "params": params,
        "status": "pending",
        "created_at": now,
        "expires_at": expires_at,
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "SHN-Dashboard/1.0"

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, bytes):
            raw = body
        else:
            if isinstance(body, (dict, list)):
                body = json.dumps(body, ensure_ascii=False)
            raw = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            try:
                with open(HTML_FILE, "rb") as f:
                    self._send(200, f.read(), "text/html; charset=utf-8")
            except Exception:
                self._send(500, "dashboard.html tidak ditemukan", "text/plain; charset=utf-8")
        elif path == "/state.json":
            self._send(200, load_state())
        elif path == "/approvals.json":
            self._send(200, load_approvals())
        else:
            self._send(404, "not found", "text/plain; charset=utf-8")

    def do_POST(self):
        path = self.path.split("?")[0]
        if path not in ("/approve", "/dismiss"):
            self._send(404, "not found", "text/plain; charset=utf-8")
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8", "replace").strip()
        except Exception:
            raw = ""
        approval_id = raw
        try:
            parsed = json.loads(raw) if raw else {}
            if isinstance(parsed, dict):
                approval_id = str(parsed.get("id") or parsed.get("incident_id") or approval_id)
        except Exception:
            pass
        approval_id = approval_id.strip()
        if not approval_id:
            self._send(400, {"ok": False, "error": "body harus berisi id insiden"})
            return

        lock = APPROVALS_FILE + ".lock"
        if not acquire_lock(lock):
            self._send(503, {"ok": False, "error": "approvals.json sedang diproses agent; coba lagi"})
            return
        try:
            data = load_approvals()
            item = find_approval(data, approval_id)
            if item is None:
                item = make_approval_from_state(load_state(), approval_id)
                if item is None:
                    self._send(400, {"ok": False, "error": "approval tidak dikenal atau tidak sedang menunggu"})
                    return
                data.setdefault("approvals", []).append(item)
            if path == "/approve":
                if item.get("status") != "pending" or time.time() > float(item.get("expires_at", 0)):
                    self._send(400, {"ok": False, "error": "approval sudah kedaluwarsa atau bukan pending"})
                    return
                item["status"] = "approved"
                item["executed"] = False
                item["approved_by"] = "dashboard"
                item["approved_at"] = time.time()
            else:
                if item.get("status") not in ("pending", "expired"):
                    self._send(400, {"ok": False, "error": "approval sudah diproses"})
                    return
                item["status"] = "dismissed"
                item["executed"] = False
            save_approvals(data)
            self._send(200, {"ok": True, "id": approval_id, "status": item["status"]})
        finally:
            release_lock(lock)

    def log_message(self, fmt, *args):
        return


if __name__ == "__main__":
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"dashboard: http://{HOST if HOST != '0.0.0.0' else 'localhost'}:{PORT}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass