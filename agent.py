#!/usr/bin/env python3
"""Self-Healing Network + AI Agent untuk lab hybrid-shn (containerlab/FRR).

Arsitektur mengikuti MAPE-K (autonomic computing), kerangka yang dipakai
sistem self-healing di industri, diskalakan ke lab:
  Monitor  : polling metrik/status routing tiap siklus (transport docker/SSH)
  Analyze  : baseline adaptif (EWMA), deteksi anomali tak dikenal, korelasi
             gejala, prediksi tren latensi sebelum ambang terlampaui
  Plan     : playbook aksi + policy auto/manual/terlarang (agent_config.json)
  Execute  : aksi tervalidasi + verifikasi + rollback + eskalasi
  Knowledge: histori metrik/insiden/baseline di SQLite (knowledge.db)

Agent tidak tahu masalah apa yang akan datang atau berapa banyak: setiap
siklus ia memindai semua gejala dan menangani SEMUA insiden yang terdeteksi
secara paralel. AI opsional (DeepSeek via DEEPSEEK_API_KEY, atau Gemini via
GEMINI_API_KEY) dipanggil bersamaan dalam thread terpisah per insiden; tanpa
API, aturan lokal tetap jalan.

Kontrak agent_state.json mengikuti permintaan: status, latency_ms, pps,
active_path, confidence, diagnosis, recommended_action, pending_approval,
link_status, incidents, active_actions, history.

Jalankan: python3 agent.py
"""
import atexit
import ipaddress
import json
import math
import sqlite3
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

BASE = os.path.dirname(os.path.abspath(__file__))


def _load_dotenv(path):
    """Muat KEY=VALUE dari file .env tanpa menimpa env yang sudah ada di shell."""
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                if line.startswith("export "):
                    line = line[len("export "):]
                key, val = line.split("=", 1)
                key, val = key.strip(), val.strip()
                if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
                    val = val[1:-1]
                if key and not os.environ.get(key):
                    os.environ[key] = val
    except OSError:
        pass


_load_dotenv(os.path.join(BASE, ".env"))

PREFIX = "clab-shn"
ROUTERS = ("r1", "r2", "r3")
DESTINATIONS = ("10.0.1.2", "10.0.4.2", "10.0.5.2", "10.0.2.2")
CLIENT_HOSTS = ("pc1", "pc3", "pc4")
DEFAULT_PC_IP = {"pc1": "10.0.1.2", "pc3": "10.0.4.2", "pc4": "10.0.5.2"}

STATE_FILE = os.path.join(BASE, "agent_state.json")
EVENTS_FILE = os.path.join(BASE, "agent_events.jsonl")
APPROVALS_FILE = os.path.join(BASE, "approvals.json")
RUNTIME_FILE = os.path.join(BASE, "agent_runtime.json")
CONFIG_FILE = os.path.join(BASE, "agent_config.json")
LOCK_FILE = os.path.join(BASE, "agent.lock")
RESET_FLAG = os.path.join(BASE, ".reset")
KNOWLEDGE_DB = os.environ.get("SHN_KNOWLEDGE_DB", os.path.join(BASE, "knowledge.db"))
KNOWLEDGE_ENABLED = os.environ.get("SHN_KNOWLEDGE", "1") != "0"

INTERVAL = 2
VERIFY_CYCLES = 4
MAX_ATTEMPTS = 3
APPROVAL_WAIT_S = 15
RESTORE_CYCLES = 15
LAT_THRESHOLD_MS = 100
PPS_FLOOD_THRESHOLD = 20
COST_HIGH = 100
COST_NORMAL = 1

WHITELIST = {
    "RAISE_COST", "RESTORE_COST", "RATE_LIMIT_IP",
    "RATE_LIMIT_SUBNET", "BLOCK_IP", "SET_OSPF_TIMER", "NONE",
}

# Model default Gemini API. Model lama seperti gemini-2.0-flash sudah
# dimatikan Google (1 Juni 2026) dan akan selalu gagal 404 walau API key benar.
# Bisa diganti lewat agent_config.json ("gemini_model") atau env GEMINI_MODEL.
DEFAULT_GEMINI_MODEL = "gemini-3.8-flash"
# DeepSeek API (OpenAI-compatible). "deepseek-flash" adalah nama model resmi
# untuk DeepSeek-V4.1-Flash; bisa diganti lewat config/env DEEPSEEK_MODEL.
DEFAULT_DEEPSEEK_MODEL = "deepseek-flash"
DEFAULT_DEEPSEEK_BASE_URL = "https://api.deepseek.com"


# ---------------------------------------------------------------- transport
# Agent hanya bicara ke perangkat lewat lapisan ini. Di lab transport-nya
# docker exec; ke router fisik tinggal ganti SHN_TRANSPORT=ssh dan petakan
# nama perangkat ke host SSH lewat SHN_SSH_HOSTS (JSON), otak agent tidak
# berubah. Ini meniru cara produksi: management plane terpisah dari data plane.
class DockerTransport:
    def exec(self, device, *args, timeout=8):
        try:
            p = subprocess.run(
                ["docker", "exec", device, *args],
                capture_output=True, text=True, timeout=timeout,
            )
            return p.returncode, p.stdout, p.stderr
        except Exception:
            return 1, "", ""


class SshTransport:
    def __init__(self):
        try:
            self.hosts = json.loads(os.environ.get("SHN_SSH_HOSTS", "{}"))
        except Exception:
            self.hosts = {}

    def exec(self, device, *args, timeout=8):
        host = self.hosts.get(device, device)
        try:
            p = subprocess.run(
                ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
                 host, *args],
                capture_output=True, text=True, timeout=timeout,
            )
            return p.returncode, p.stdout, p.stderr
        except Exception:
            return 1, "", ""


TRANSPORT = SshTransport() if os.environ.get("SHN_TRANSPORT") == "ssh" else DockerTransport()


def docker_exec(container, *args, timeout=8):
    return TRANSPORT.exec(container, *args, timeout=timeout)


def vtysh(router, *commands):
    args = ["vtysh"]
    for command in commands:
        args += ["-c", command]
    return docker_exec(f"{PREFIX}-{router}", *args)[1]


def iso(ts):
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


def write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


def read_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return default


def append_event(event, message, severity="info", action=None, incident_id=None):
    rec = {
        "ts": time.time(),
        "time": iso(time.time()),
        "event": event,
        "message": message,
        "severity": severity,
        "action": action,
    }
    if incident_id:
        rec["incident_id"] = incident_id
    with open(EVENTS_FILE, "a") as f:
        f.write(json.dumps(rec) + "\n")
    print(f"[{rec['time']}] {event}: {message}", flush=True)
    return rec


def _as_bool(value):
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def load_config():
    cfg = read_json(CONFIG_FILE, {})
    auto = set(cfg.get("auto", ["RAISE_COST", "RESTORE_COST", "RATE_LIMIT_IP", "RATE_LIMIT_SUBNET"]))
    manual = set(cfg.get("manual", ["BLOCK_IP", "SET_OSPF_TIMER"]))
    return {
        "ai_provider": (os.environ.get("AI_PROVIDER") or cfg.get("ai_provider") or "auto").strip().lower(),
        "deepseek_model": os.environ.get("DEEPSEEK_MODEL") or cfg.get("deepseek_model") or DEFAULT_DEEPSEEK_MODEL,
        "deepseek_base_url": (os.environ.get("DEEPSEEK_BASE_URL") or cfg.get("deepseek_base_url")
                              or DEFAULT_DEEPSEEK_BASE_URL).strip(),
        "deepseek_thinking": _as_bool(os.environ.get("DEEPSEEK_THINKING", cfg.get("deepseek_thinking", False))),
        "interval_s": int(cfg.get("interval_s", INTERVAL)),
        "verify_cycles": int(cfg.get("verify_cycles", VERIFY_CYCLES)),
        "max_attempts": int(cfg.get("max_attempts", MAX_ATTEMPTS)),
        "approval_wait_s": int(cfg.get("approval_wait_s", APPROVAL_WAIT_S)),
        "restore_cycles": int(cfg.get("restore_cycles", cfg.get("restore_normal_cycles", RESTORE_CYCLES))),
        "latency_threshold_ms": float(cfg.get("latency_threshold_ms", LAT_THRESHOLD_MS)),
        "pps_flood_threshold": float(cfg.get("pps_flood_threshold", PPS_FLOOD_THRESHOLD)),
        "backup_latency_threshold_ms": float(cfg.get("backup_latency_threshold_ms", cfg.get("latency_threshold_ms", LAT_THRESHOLD_MS))),
        "hysteresis_pct": float(cfg.get("hysteresis_pct", 20)),
        "cooldown_cycles": int(cfg.get("cooldown_cycles", 10)),
        "action_ttl_cycles": int(cfg.get("action_ttl_cycles", 900)),
        "auto": auto,
        "manual": manual,
        "gemini_model": os.environ.get("GEMINI_MODEL") or cfg.get("gemini_model") or DEFAULT_GEMINI_MODEL,
    }


def recovery_threshold(cfg, key="latency_threshold_ms"):
    """Ambang pulih dengan hysteresis: harus jelas di bawah ambang gangguan."""
    base = float(cfg.get(key, LAT_THRESHOLD_MS))
    hyst = max(0.0, min(90.0, float(cfg.get("hysteresis_pct", 20))))
    return base * (1.0 - hyst / 100.0)


# ---------------------------------------------------------------- knowledge
# Knowledge (MAPE-K): histori metrik, insiden, dan baseline disimpan di
# SQLite supaya agent tidak mulai dari nol tiap dinyalakan dan hasil demo
# bisa diaudit (berapa insiden, berapa sembuh sendiri, MTTR).
_knowledge_ready = False


def _knowledge_conn():
    global _knowledge_ready
    conn = sqlite3.connect(KNOWLEDGE_DB, timeout=5)
    if not _knowledge_ready:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS metric_samples (
                ts REAL, link_latency_ms REAL, e2e_latency_ms REAL,
                e2e_loss_pct REAL, pps_r3_eth1 REAL, active_path TEXT
            );
            CREATE TABLE IF NOT EXISTS incident_history (
                id TEXT PRIMARY KEY, jenis TEXT, penyebab TEXT, aksi TEXT,
                status TEXT, mttr REAL, created_ts REAL, updated_ts REAL
            );
            CREATE TABLE IF NOT EXISTS baseline_state (
                metric TEXT PRIMARY KEY, mean REAL, var REAL, samples INTEGER
            );
            CREATE TABLE IF NOT EXISTS action_stats (
                jenis TEXT, action TEXT, success INTEGER DEFAULT 0, fail INTEGER DEFAULT 0,
                PRIMARY KEY (jenis, action)
            );
            """
        )
        conn.commit()
        _knowledge_ready = True
    return conn


def knowledge_record_sample(metrics, active_path):
    if not KNOWLEDGE_ENABLED:
        return
    try:
        conn = _knowledge_conn()
        conn.execute(
            "INSERT INTO metric_samples VALUES (?,?,?,?,?,?)",
            (time.time(), metrics.get("link_latency_ms"),
             metrics.get("e2e_latency_ms"), metrics.get("e2e_loss_pct"),
             metrics.get("pps_r3_eth1"), active_path),
        )
        conn.commit()
        conn.close()
    except Exception:
        pass


def knowledge_record_incident(inc):
    if not KNOWLEDGE_ENABLED:
        return
    try:
        conn = _knowledge_conn()
        conn.execute(
            """INSERT INTO incident_history VALUES (?,?,?,?,?,?,?,?)
               ON CONFLICT(id) DO UPDATE SET status=excluded.status,
                   aksi=excluded.aksi, mttr=excluded.mttr,
                   updated_ts=excluded.updated_ts""",
            (inc["id"], inc["jenis"], inc["penyebab"], inc.get("aksi"),
             inc["status"], inc.get("mttr"), inc.get("created_ts"), time.time()),
        )
        conn.commit()
        conn.close()
    except Exception:
        pass


def knowledge_summary():
    if not KNOWLEDGE_ENABLED:
        return {"enabled": False}
    try:
        conn = _knowledge_conn()
        total, healed, avg_mttr = conn.execute(
            """SELECT COUNT(*),
                      SUM(CASE WHEN status='TERPULIH' THEN 1 ELSE 0 END),
                      AVG(mttr) FROM incident_history"""
        ).fetchone()
        samples = conn.execute("SELECT COUNT(*) FROM metric_samples").fetchone()[0]
        stats = [
            {"jenis": r[0], "action": r[1], "success": r[2], "fail": r[3]}
            for r in conn.execute(
                "SELECT jenis, action, success, fail FROM action_stats ORDER BY jenis, action")
        ]
        conn.close()
        return {
            "enabled": True,
            "metric_samples": samples,
            "incidents_total": total or 0,
            "incidents_healed": healed or 0,
            "avg_mttr_s": round(avg_mttr, 1) if avg_mttr else None,
            "action_stats": stats,
        }
    except Exception:
        return {"enabled": False}


def knowledge_next_incident_seq():
    """Nomor urut terakhir di DB supaya ID insiden tidak bentrok antar restart."""
    if not KNOWLEDGE_ENABLED:
        return 0
    try:
        conn = _knowledge_conn()
        row = conn.execute(
            "SELECT MAX(CAST(SUBSTR(id, 5) AS INTEGER)) FROM incident_history"
        ).fetchone()
        conn.close()
        return int(row[0]) if row and row[0] else 0
    except Exception:
        return 0


def knowledge_load_incidents(limit=50):
    """Muat histori insiden dari DB saat startup agar state tidak mulai kosong."""
    if not KNOWLEDGE_ENABLED:
        return
    try:
        conn = _knowledge_conn()
        rows = conn.execute(
            """SELECT id, jenis, penyebab, aksi, status, mttr, created_ts
               FROM incident_history ORDER BY created_ts DESC LIMIT ?""",
            (limit,),
        ).fetchall()
        conn.close()
    except Exception:
        return
    existing = {inc["id"] for inc in INCIDENTS}
    for id_, jenis, penyebab, aksi, status, mttr, created in reversed(rows):
        if id_ in existing:
            continue
        INCIDENTS.append({
            "id": id_, "key": None, "waktu": iso(created or time.time()),
            "created_ts": created or time.time(), "jenis": jenis,
            "penyebab": penyebab or "", "aksi": aksi or "NONE", "params": {},
            "manual": False, "approved_by": None, "status": status,
            "mttr": mttr, "verify_cycles": 0, "attempts": 0,
            "action_applied": False, "ai_recommendation": None,
            "historic": True,
        })
    del INCIDENTS[:-50]


def knowledge_record_action(jenis, action, ok):
    """Catat berhasil/gagal sebuah aksi untuk pembelajaran pemilihan aksi."""
    if not KNOWLEDGE_ENABLED or not action or action == "NONE":
        return
    try:
        conn = _knowledge_conn()
        col = "success" if ok else "fail"
        conn.execute(
            f"""INSERT INTO action_stats (jenis, action, success, fail)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(jenis, action) DO UPDATE SET {col} = {col} + 1""",
            (jenis, action, 1 if ok else 0, 0 if ok else 1),
        )
        conn.commit()
        conn.close()
    except Exception:
        pass


# Kandidat aksi per jenis gejala (aksi pertama = default rule-based).
ACTION_CANDIDATES = {
    "SLOW_LINK": ["RAISE_COST"],
    "FLOOD_IP": ["RATE_LIMIT_IP", "BLOCK_IP"],
    "FLOOD_SUBNET": ["RATE_LIMIT_SUBNET"],
    "UNKNOWN_ANOMALY": ["RAISE_COST"],
    "TIMER_MISMATCH": ["SET_OSPF_TIMER"],
    "LINK_DOWN": ["NONE"],
    "BACKUP_DEGRADED": ["NONE"],
}


def knowledge_preferred_action(jenis, default_action, cfg):
    """Pilih aksi auto dengan riwayat keberhasilan terbaik (Laplace smoothing).

    Aksi manual tidak dipilih otomatis; default dipertahankan bila belum ada data.
    """
    if not KNOWLEDGE_ENABLED:
        return default_action
    manual = cfg.get("manual", set())
    options = [
        a for a in ACTION_CANDIDATES.get(jenis, [])
        if a == default_action or (a not in manual and a != "NONE")
    ]
    if len(options) < 2:
        return default_action
    try:
        conn = _knowledge_conn()
        marks = ",".join("?" * len(options))
        rows = conn.execute(
            f"SELECT action, success, fail FROM action_stats WHERE jenis=? AND action IN ({marks})",
            [jenis, *options],
        ).fetchall()
        conn.close()
    except Exception:
        return default_action
    if not rows:
        return default_action
    stats = {a: (s or 0, f or 0) for a, s, f in rows}
    best_action, best_score = default_action, -1.0
    for action in options:
        s, f = stats.get(action, (0, 0))
        if s + f == 0:
            continue
        score = (s + 0.5) / (s + f + 1.0)
        if score > best_score:
            best_action, best_score = action, score
    return best_action


# ---------------------------------------------------------------- baseline
# Baseline adaptif: rata-rata dan varians bergerak (EWMA) per metrik, hanya
# diperbarui saat jaringan dinilai normal. Ambang anomali mengikuti pola
# jaringan sendiri, bukan angka statis: ramai wajar tidak jadi alarm, dan
# lonjakan kecil tapi tidak wajar tetap ketahuan.
class Baseline:
    def __init__(self, alpha=0.1):
        self.alpha = alpha
        self.mean = None
        self.var = 0.0
        self.samples = 0

    def update(self, value):
        if value is None:
            return
        if self.mean is None:
            self.mean = float(value)
            self.var = 0.0
        else:
            delta = value - self.mean
            self.mean += self.alpha * delta
            self.var = (1 - self.alpha) * (self.var + self.alpha * delta * delta)
        self.samples += 1

    @property
    def sd(self):
        return math.sqrt(self.var)

    def zscore(self, value):
        if value is None or self.mean is None or self.samples < 10:
            return 0.0
        return (value - self.mean) / max(self.sd, 0.05)

    def describe(self):
        if self.mean is None:
            return None
        return {"mean": round(self.mean, 2), "sd": round(self.sd, 2),
                "samples": self.samples}


BASELINES = {
    "link_latency_ms": Baseline(),
    "e2e_latency_ms": Baseline(),
    "pps_r3_eth1": Baseline(),
}
# Riwayat latensi link untuk prediksi tren (Analyze): 30 sampel terakhir.
LINK_LATENCY_HISTORY = deque(maxlen=30)


def load_baselines():
    if not KNOWLEDGE_ENABLED:
        return
    try:
        conn = _knowledge_conn()
        for metric, mean, var, samples in conn.execute(
                "SELECT metric, mean, var, samples FROM baseline_state"):
            if metric in BASELINES and mean is not None:
                BASELINES[metric].mean = mean
                BASELINES[metric].var = var or 0.0
                BASELINES[metric].samples = samples or 0
        conn.close()
    except Exception:
        pass


def save_baselines():
    if not KNOWLEDGE_ENABLED:
        return
    try:
        conn = _knowledge_conn()
        for metric, base in BASELINES.items():
            if base.mean is not None:
                conn.execute(
                    """INSERT INTO baseline_state VALUES (?,?,?,?)
                       ON CONFLICT(metric) DO UPDATE SET mean=excluded.mean,
                           var=excluded.var, samples=excluded.samples""",
                    (metric, base.mean, base.var, base.samples),
                )
        conn.commit()
        conn.close()
    except Exception:
        pass


def update_baselines(metrics, issues, cfg=None):
    """Belajar hanya dari kondisi normal, jangan belajar dari gangguan."""
    cfg = cfg or load_config()
    lat_thr = cfg.get("latency_threshold_ms", LAT_THRESHOLD_MS)
    kinds = {key for key, _ in issues}
    if "SLOW_LINK" not in kinds and "LINK_DOWN" not in kinds:
        value = metrics.get("link_latency_ms")
        if value is not None and value < lat_thr:
            BASELINES["link_latency_ms"].update(value)
    if not kinds:
        BASELINES["e2e_latency_ms"].update(metrics.get("e2e_latency_ms"))
        BASELINES["pps_r3_eth1"].update(metrics.get("pps_r3_eth1"))
    save_baselines()


def predict_slow_link(cfg=None):
    """Prediksi tren: latensi naik konsisten dan akan menembus ambang.

    Mengembalikan (slope_per_siklus, siklus_menuju_ambang) atau None.
    Aksi preventif diambil sebelum ambang terlampaui, bukan sesudahnya.
    """
    cfg = cfg or load_config()
    lat_thr = cfg.get("latency_threshold_ms", LAT_THRESHOLD_MS)
    # Hanya jendela terakhir: sampel normal lama tidak boleh mengencerkan tren.
    values = list(LINK_LATENCY_HISTORY)[-8:]
    if len(values) < 5:
        return None
    n = len(values)
    xs = list(range(n))
    mean_x = sum(xs) / n
    mean_y = sum(values) / n
    denom = sum((x - mean_x) ** 2 for x in xs)
    if denom == 0:
        return None
    slope = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, values)) / denom
    current = values[-1]
    if current < 40 or current >= lat_thr or slope < 5:
        return None
    cycles_to_threshold = (lat_thr - current) / slope
    if cycles_to_threshold > 10:
        return None
    return slope, cycles_to_threshold


def acquire_file_lock(path, timeout=2.0, stale_s=10.0):
    """Lock file sederhana lintas proses (agent vs dashboard) untuk approvals.json."""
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


def release_file_lock(path):
    try:
        os.remove(path)
    except OSError:
        pass


def _pid_alive(pid):
    if not pid or pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, int(pid))
            if handle:
                ctypes.windll.kernel32.CloseHandle(handle)
                return True
            return False
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def acquire_instance_lock():
    """Cegah dua agent berjalan bersamaan (mis. agent.py + watchdog.sh)."""
    for _ in range(2):
        try:
            fd = os.open(LOCK_FILE, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            return True
        except FileExistsError:
            try:
                with open(LOCK_FILE) as f:
                    pid = int((f.read().strip() or "0"))
            except Exception:
                pid = 0
            if pid == os.getpid():
                return False
            if pid and _pid_alive(pid):
                print(f"agent lain sudah berjalan (pid {pid}); keluar.", flush=True)
                return False
            # Lock basi (proses pemilik sudah mati): bersihkan lalu coba lagi.
            try:
                os.remove(LOCK_FILE)
            except OSError:
                pass
        except OSError:
            return False
    return False


def release_instance_lock():
    try:
        with open(LOCK_FILE) as f:
            pid = int((f.read().strip() or "0"))
    except Exception:
        pid = 0
    if pid and pid != os.getpid():
        return
    release_file_lock(LOCK_FILE)


def load_approvals():
    data = read_json(APPROVALS_FILE, {"approvals": []})
    if not isinstance(data, dict):
        data = {"approvals": []}
    data.setdefault("approvals", [])
    return data


def save_approvals(data):
    write_json(APPROVALS_FILE, data)


def get_approval(approval_id):
    data = load_approvals()
    for item in data.get("approvals", []):
        if item.get("id") == approval_id:
            return item
    return None


def ensure_approval(incident, action, params, wait_s):
    lock = APPROVALS_FILE + ".lock"
    locked = acquire_file_lock(lock)
    try:
        data = load_approvals()
        now = time.time()
        existing = None
        for item in data.get("approvals", []):
            if item.get("id") == incident["id"]:
                existing = item
                break
        if existing is None:
            existing = {
                "id": incident["id"],
                "incident_id": incident["id"],
                "action": action,
                "params": params,
                "status": "pending",
                "created_at": now,
                "expires_at": now + wait_s,
            }
            data.setdefault("approvals", []).append(existing)
            save_approvals(data)
        else:
            existing["action"] = action
            existing["params"] = params
            if existing.get("status") in ("pending", "expired"):
                existing["status"] = "pending"
                existing["created_at"] = now
                existing["expires_at"] = now + wait_s
                existing.pop("approved_at", None)
                existing.pop("executed", None)
            save_approvals(data)
        return existing
    finally:
        if locked:
            release_file_lock(lock)


# ---------------------------------------------------------------- monitoring
def parse_route(router, destination):
    out = vtysh(router, f"show ip route {destination}")
    m = re.search(r"\*\s*(\S+?),\s*via\s*(\S+?)(?:,|$)", out)
    if m:
        nexthop, iface = m.group(1), m.group(2)
    else:
        m2 = re.search(r"\*\s*directly connected,\s*(\S+)", out)
        if not m2:
            return None
        nexthop, iface = "connected", m2.group(1)
    mb = re.search(r"metric\s+(\d+)[^\n]*\bbest\b", out)
    return {
        "nexthop": nexthop,
        "iface": iface,
        "metric": int(mb.group(1)) if mb else None,
    }


def count_ospf_full(router):
    out = vtysh(router, "show ip ospf neighbor")
    return len(re.findall(r"\bFull/", out))


def neighbor_full(router, address):
    out = vtysh(router, "show ip ospf neighbor")
    for line in out.splitlines():
        if address in line and re.search(r"\bFull/", line):
            return True
    return False


def bfd_up(router):
    out = vtysh(router, "show bfd peers")
    return len(re.findall(r"Status:\s*up", out))


def ospf_cost(router, iface):
    out = vtysh(router, f"show ip ospf interface {iface}")
    m = re.search(r"Cost:\s*(\d+)", out)
    return int(m.group(1)) if m else None


def ospf_timers(router, iface):
    out = vtysh(router, f"show ip ospf interface {iface}")
    m = re.search(r"Hello\s+(\d+)s?,?\s+Dead\s+(\d+)s?", out)
    if m:
        return int(m.group(1)), int(m.group(2))
    m2 = re.search(r"Hello\s+(\d+),\s+Dead\s+(\d+)", out)
    if m2:
        return int(m2.group(1)), int(m2.group(2))
    return None


def ping_stats(container, destination, count=3, wait=2):
    rc, out, _ = docker_exec(
        container, "ping", "-c", str(count), "-i", "0.3", "-W", str(wait), destination,
        timeout=wait * count + 3,
    )
    if rc != 0:
        # coba tanpa interval untuk BusyBox tertentu
        rc, out, _ = docker_exec(
            container, "ping", "-c", str(count), "-W", str(wait), destination, timeout=wait * count + 3,
        )
    if rc != 0:
        return None, 100.0
    m = re.search(r"rtt[^=]*=\s*([0-9.]+)/([0-9.]+)/([0-9.]+)", out)
    if not m:
        m2 = re.search(r"round-trip.*?=\s*([0-9.]+)/([0-9.]+)/([0-9.]+)", out)
        if not m2:
            return None, 0.0
        m = m2
    latency = float(m.group(2))
    lm = re.search(r"(\d+)% packet loss", out)
    loss = float(lm.group(1)) if lm else 0.0
    return latency, loss


def read_rx_packets(container, iface):
    rc, out, _ = docker_exec(container, "cat", "/proc/net/dev", timeout=8)
    if rc != 0:
        return None
    for line in out.splitlines():
        if line.strip().startswith(iface + ":"):
            parts = line.split()
            try:
                return int(parts[2])
            except (IndexError, ValueError):
                return None
    return None


def pc_addresses(host):
    """IP (termasuk alias) host client di eth1."""
    default = DEFAULT_PC_IP.get(host, "10.0.1.2")
    rc, out, _ = docker_exec(f"{PREFIX}-{host}", "ip", "-o", "addr", "show", "dev", "eth1", timeout=8)
    if rc != 0:
        return [default]
    addrs = []
    for line in out.splitlines():
        m = re.search(r"inet\s+(\d+\.\d+\.\d+\.\d+)", line)
        if m:
            addrs.append(m.group(1))
    return addrs or [default]


def pc1_addresses():
    return pc_addresses("pc1")


FLOOD_SOURCES = (
    # (key pps ingress, host, interface r1)
    ("pps_r1_eth1", "pc1", "eth1"),
    ("pps_r1_eth4", "pc3", "eth4"),
    ("pps_r1_eth5", "pc4", "eth5"),
)
PPS_KEY_BY_IFACE = {"eth1": "pps_r1_eth1", "eth4": "pps_r1_eth4", "eth5": "pps_r1_eth5"}
STATIC_IPS = {"10.0.1.2", "10.0.4.2", "10.0.5.2"}
PROTOCOLS = ("icmp", "tcp", "udp")


def flood_target(metrics, cfg=None):
    """Host/interface dengan ingress PPS tertinggi di atas ambang banjir."""
    cfg = cfg or load_config()
    threshold = cfg.get("pps_flood_threshold", PPS_FLOOD_THRESHOLD)
    best = None
    for key, host, iface in FLOOD_SOURCES:
        pps = metrics.get(key) or 0
        if pps > threshold and (best is None or pps > best[0]):
            best = (pps, host, iface, key)
    if best is None:
        return None
    pps, host, iface, key = best
    default_ip = DEFAULT_PC_IP.get(host, "10.0.1.2")
    ips = metrics.get("source_ips") or [default_ip]
    # source_ips dihitung dari host dengan pps tertinggi; kalau daftar yang
    # diberikan milik subnet host lain (mis. dipanggil langsung di tes),
    # pakai IP default host terpilih.
    prefix = default_ip.rsplit(".", 1)[0] + "."
    if not any(str(ip).startswith(prefix) for ip in ips):
        ips = [default_ip]
    aliases = [ip for ip in ips if ip != default_ip and ip not in STATIC_IPS]
    subnet = str(ipaddress.ip_network(f"{default_ip}/24", strict=False))
    proto_scores = {p: metrics.get(f"pps_r1_{p}") or 0 for p in PROTOCOLS}
    protocol = max(proto_scores, key=proto_scores.get) if any(proto_scores.values()) else "icmp"
    return {
        "host": host, "iface": iface, "pps_key": key, "pps": pps,
        "ips": ips, "aliases": aliases, "subnet": subnet, "protocol": protocol,
    }


def flood_source_ips(metrics, cfg=None):
    """Sumber IP yang benar-benar ber-traffic tinggi, bukan sekadar IP default."""
    cfg = cfg or load_config()
    threshold = cfg.get("pps_flood_threshold", PPS_FLOOD_THRESHOLD)
    candidates = []
    for key, host, _iface in FLOOD_SOURCES:
        pps = metrics.get(key) or 0
        if pps > threshold:
            candidates.append((pps, host))
    if not candidates:
        return pc1_addresses()
    host = max(candidates, key=lambda item: item[0])[1]
    return pc_addresses(host)


def read_rx_counters(container):
    """/proc/net/dev satu container -> {iface: rx_packets} (satu docker exec)."""
    rc, out, _ = docker_exec(container, "cat", "/proc/net/dev", timeout=8)
    if rc != 0:
        return {}
    counters = {}
    for line in out.splitlines():
        if ":" not in line:
            continue
        iface, rest = line.split(":", 1)
        parts = rest.split()
        try:
            counters[iface.strip()] = int(parts[0])
        except (IndexError, ValueError):
            continue
    return counters


def read_proto_counters(container):
    """Counter paket ICMP/TCP/UDP dari /proc/net/snmp untuk deteksi protokol banjir."""
    rc, out, _ = docker_exec(container, "cat", "/proc/net/snmp", timeout=8)
    if rc != 0:
        return None
    lines = out.splitlines()
    result = {}
    specs = (("icmp", "Icmp", "InMsgs"), ("tcp", "Tcp", "InSegs"), ("udp", "Udp", "InDatagrams"))
    for key, proto, field in specs:
        result[key] = None
        for i in range(len(lines) - 1):
            head = lines[i].split()
            vals = lines[i + 1].split()
            if not head or not vals or head[0] != proto + ":" or vals[0] != proto + ":":
                continue
            if field in head:
                try:
                    result[key] = int(vals[head.index(field)])
                except (ValueError, IndexError):
                    pass
            break
    return result


def read_counter_snapshot():
    """Satu kali baca counter per container: 1 exec r1, 1 exec r3, 1 exec snmp."""
    snap = {}
    r1 = read_rx_counters(f"{PREFIX}-r1")
    r3 = read_rx_counters(f"{PREFIX}-r3")
    for key, counters, iface in (
        ("r1_eth1", r1, "eth1"), ("r1_eth4", r1, "eth4"),
        ("r1_eth5", r1, "eth5"), ("r3_eth1", r3, "eth1"),
    ):
        snap[key] = counters.get(iface)
    snap["proto"] = read_proto_counters(f"{PREFIX}-r1") or {}
    return snap


def collect_metrics():
    """Satu set pengukuran; probe dijalankan paralel supaya siklus lebih cepat."""
    probes = {
        "link": lambda: ping_stats(f"{PREFIX}-r1", "10.0.13.2", 3, 1),
        "e2e": lambda: ping_stats(f"{PREFIX}-pc1", "10.0.2.2", 2, 1),
        "backup1": lambda: ping_stats(f"{PREFIX}-r1", "10.0.12.2", 2, 1),
        "backup2": lambda: ping_stats(f"{PREFIX}-r2", "10.0.23.2", 2, 1),
        "e2e_pc3": lambda: ping_stats(f"{PREFIX}-pc3", "10.0.2.2", 1, 1),
        "e2e_pc4": lambda: ping_stats(f"{PREFIX}-pc4", "10.0.2.2", 1, 1),
    }
    res = {}
    with ThreadPoolExecutor(max_workers=len(probes)) as ex:
        futs = {k: ex.submit(fn) for k, fn in probes.items()}
        for key, fut in futs.items():
            try:
                res[key] = fut.result()
            except Exception:
                res[key] = (None, 100.0)
    link_lat, link_loss = res["link"]
    e2e_lat, e2e_loss = res["e2e"]
    b1_lat, b1_loss = res["backup1"]
    b2_lat, b2_loss = res["backup2"]
    p3_lat, p3_loss = res["e2e_pc3"]
    p4_lat, p4_loss = res["e2e_pc4"]
    return {
        "link_latency_ms": link_lat,
        "link_loss_pct": link_loss,
        "e2e_latency_ms": e2e_lat,
        "e2e_loss_pct": e2e_loss,
        "e2e_pc3_latency_ms": p3_lat,
        "e2e_pc3_loss_pct": p3_loss,
        "e2e_pc4_latency_ms": p4_lat,
        "e2e_pc4_loss_pct": p4_loss,
        "backup1_latency_ms": b1_lat,
        "backup1_loss_pct": b1_loss,
        "backup2_latency_ms": b2_lat,
        "backup2_loss_pct": b2_loss,
        "pps_r1_eth1": 0.0,
        "pps_r1_eth4": 0.0,
        "pps_r1_eth5": 0.0,
        "pps_r1_icmp": 0.0,
        "pps_r1_tcp": 0.0,
        "pps_r1_udp": 0.0,
        "pps_r3_eth1": 0.0,
        "source_ips": pc1_addresses(),
    }


def collect_routers():
    routers = {}
    for r in ROUTERS:
        routes = {}
        if r == "r1":
            routes["10.0.2.2"] = parse_route(r, "10.0.2.2")
        elif r == "r3":
            routes["10.0.1.2"] = parse_route(r, "10.0.1.2")
        routers[r] = {
            "ospf_full": 0,
            "bfd_up": 0,
            "routes": routes,
            "healthy": bool(routes),
        }
    return routers


def build_link_status(routers, metrics, active_path, cfg=None):
    links = {}
    thr = (cfg or {}).get("latency_threshold_ms", LAT_THRESHOLD_MS)

    # active_path dari active_path_from_route(): "utama (r1-r3)" /
    # "cadangan (r1-r2-r3)", bukan sekadar "utama"/"cadangan".
    utama = str(active_path or "").startswith("utama")
    cadangan = str(active_path or "").startswith("cadangan")
    tasks = [
        ("r1-eth1", f"{PREFIX}-r1", "10.0.1.2", None, True),
        ("r1-eth2", f"{PREFIX}-r1", "10.0.13.2", lambda: ospf_cost("r1", "eth2"), utama),
        ("r1-eth3", f"{PREFIX}-r1", "10.0.12.2", lambda: ospf_cost("r1", "eth3"), cadangan),
        ("r1-eth4", f"{PREFIX}-r1", "10.0.4.2", None, False),
        ("r1-eth5", f"{PREFIX}-r1", "10.0.5.2", None, False),
        ("r2-eth1", f"{PREFIX}-r2", "10.0.12.1", lambda: ospf_cost("r2", "eth1"), cadangan),
        ("r2-eth2", f"{PREFIX}-r2", "10.0.23.1", lambda: ospf_cost("r2", "eth2"), cadangan),
        ("r3-eth1", f"{PREFIX}-r3", "10.0.2.2", None, True),
        ("r3-eth2", f"{PREFIX}-r3", "10.0.13.1", lambda: ospf_cost("r3", "eth2"), utama),
        ("r3-eth3", f"{PREFIX}-r3", "10.0.23.2", lambda: ospf_cost("r3", "eth3"), cadangan),
    ]

    def evaluate(task):
        name, container, target, cost_fn, active = task
        cost = cost_fn() if cost_fn else None
        lat, loss = ping_stats(container, target, 1, 1)
        if lat is None or loss >= 100:
            status = "bermasalah"
        elif lat > thr or loss > 5:
            status = "bermasalah"
        elif active:
            status = "aktif"
        else:
            status = "normal"
        return name, {
            "status": status,
            "latency_ms": round(lat, 2) if lat is not None else None,
            "cost": cost,
        }

    with ThreadPoolExecutor(max_workers=8) as ex:
        for name, entry in ex.map(evaluate, tasks):
            links[name] = entry
    return links


# ---------------------------------------------------------------- aksi
RULE_IP_CACHE = {}

# Template rule per protokol (adaptive remediation, bukan hanya ICMP echo).
PROTO_RULE = {
    "icmp": ["-p", "icmp", "--icmp-type", "echo-request"],
    "udp": ["-p", "udp"],
    "tcp": ["-p", "tcp", "--syn"],
}
# protokol -> (hashlimit-above, burst, limit accept subnet, burst accept)
PROTO_LIMITS = {
    "icmp": ("10/sec", "20", "25/second", "50"),
    "udp": ("50/sec", "100", "100/second", "200"),
    "tcp": ("20/sec", "40", "50/second", "100"),
}


def normalize_protocol(protocol):
    proto = str(protocol or "icmp").lower()
    return proto if proto in PROTO_RULE else "icmp"


def ip_rule_spec(ip, protocol="icmp"):
    proto = normalize_protocol(protocol)
    above, burst, _, _ = PROTO_LIMITS[proto]
    name = f"ddos-{ip.replace('.', '-')}-{proto}"
    return [
        "-s", ip, *PROTO_RULE[proto],
        "-m", "hashlimit",
        "--hashlimit-name", name,
        "--hashlimit-above", above,
        "--hashlimit-burst", burst,
        "--hashlimit-mode", "srcip",
        "-j", "DROP",
    ]


def subnet_rules(cidr, protocol="icmp"):
    proto = normalize_protocol(protocol)
    _, _, limit, burst = PROTO_LIMITS[proto]
    accept = [
        "-s", cidr, *PROTO_RULE[proto],
        "-m", "limit", "--limit", limit, "--limit-burst", burst,
        "-j", "ACCEPT",
    ]
    drop = ["-s", cidr, *PROTO_RULE[proto], "-j", "DROP"]
    return accept, drop


def rule_exists(spec):
    rc, _, _ = docker_exec(f"{PREFIX}-r1", "iptables", "-C", "FORWARD", *spec, timeout=8)
    return rc == 0


def install_rule(spec):
    if rule_exists(spec):
        return True
    rc, _, _ = docker_exec(f"{PREFIX}-r1", "iptables", "-A", "FORWARD", *spec, timeout=8)
    return rc == 0


def remove_rule(spec):
    rc, _, _ = docker_exec(f"{PREFIX}-r1", "iptables", "-D", "FORWARD", *spec, timeout=8)
    return rc == 0


def set_cost(router, cost, iface="eth2"):
    rc, _, _ = docker_exec(
        f"{PREFIX}-{router}", "vtysh",
        "-c", "configure terminal",
        "-c", f"interface {iface}",
        "-c", f"ip ospf cost {cost}",
        "-c", "end",
        timeout=8,
    )
    return rc == 0


def set_timer(router, iface, hello, dead):
    rc, _, _ = docker_exec(
        f"{PREFIX}-{router}", "vtysh",
        "-c", "configure terminal",
        "-c", f"interface {iface}",
        "-c", f"ip ospf hello-interval {hello}",
        "-c", f"ip ospf dead-interval {dead}",
        "-c", "end",
        timeout=8,
    )
    return rc == 0


def raise_cost(params=None):
    """Naikkan cost secara transaksional: gagal di tengah -> kembalikan yang sudah diubah."""
    params = params or {}
    iface = params.get("interface", "eth2")
    cost = int(params.get("cost", COST_HIGH))
    routers = params.get("routers", ["r1", "r3"])
    applied = []
    for router in routers:
        if set_cost(router, cost, iface):
            applied.append(router)
        else:
            for done in applied:
                set_cost(done, COST_NORMAL, iface)
            return False
    RULE_IP_CACHE["cost_action"] = {
        "action": "RAISE_COST",
        "params": {"routers": routers, "interface": iface, "cost": cost},
        "undo": f"set ospf cost {COST_NORMAL} pada {iface} {', '.join(routers)}",
        "persistent": False,
    }
    return True


def restore_cost(params=None):
    params = params or {}
    iface = params.get("interface", "eth2")
    routers = params.get("routers", ["r1", "r3"])
    return all(set_cost(r, COST_NORMAL, iface) for r in routers)


def rate_limit_ip(ip, protocol="icmp"):
    proto = normalize_protocol(protocol)
    spec = ip_rule_spec(ip, proto)
    if install_rule(spec):
        RULE_IP_CACHE["ip_action"] = {
            "action": "RATE_LIMIT_IP",
            "params": {"ip": ip, "protocol": proto},
            "rules": [spec],
            "undo": f"hapus rule iptables hashlimit {ip} ({proto})",
            "persistent": False,
        }
        return True
    return False


def rate_limit_subnet(cidr, protocol="icmp"):
    proto = normalize_protocol(protocol)
    accept, drop = subnet_rules(cidr, proto)
    had_accept = rule_exists(accept)
    if not install_rule(accept):
        return False
    if not install_rule(drop):
        if not had_accept:
            remove_rule(accept)
        return False
    RULE_IP_CACHE["subnet_action"] = {
        "action": "RATE_LIMIT_SUBNET",
        "params": {"cidr": cidr, "protocol": proto},
        "rules": [accept, drop],
        "undo": f"hapus rule iptables subnet {cidr} ({proto})",
        "persistent": False,
    }
    return True


def block_ip(ip):
    spec = ["-s", ip, "-j", "DROP"]
    if install_rule(spec):
        RULE_IP_CACHE["block_action"] = {
            "action": "BLOCK_IP",
            "params": {"ip": ip},
            "rules": [spec],
            "undo": f"hapus rule BLOCK_IP {ip}",
            "persistent": False,
        }
        return True
    return False


def set_ospf_timer_action(router, iface, hello, dead):
    ok = set_timer(router, iface, hello, dead)
    if ok:
        RULE_IP_CACHE["timer_action"] = {
            "action": "SET_OSPF_TIMER",
            "params": {"router": router, "interface": iface, "hello": hello, "dead": dead},
            "undo": f"set {router} {iface} hello/dead kembali",
            "persistent": True,
        }
    return ok


def persist_actions():
    """Simpan aksi aktif ke disk supaya bisa direkonsiliasi setelah agent restart."""
    try:
        write_json(RUNTIME_FILE, {"actions": ACTIVE_ACTIONS, "saved_at": time.time()})
    except Exception:
        pass


def remove_action(action):
    kind = action.get("action")
    params = action.get("params", {})
    if kind == "RAISE_COST":
        return restore_cost(params)
    if kind == "RATE_LIMIT_IP":
        return remove_rule(ip_rule_spec(params.get("ip"), params.get("protocol", "icmp")))
    if kind == "RATE_LIMIT_SUBNET":
        accept, drop = subnet_rules(params.get("cidr"), params.get("protocol", "icmp"))
        ok_drop = remove_rule(drop)
        ok_accept = remove_rule(accept)
        return ok_drop and ok_accept
    if kind == "BLOCK_IP":
        return remove_rule(["-s", params.get("ip"), "-j", "DROP"])
    if kind == "REMOVE_ALIASES":
        host = params.get("host", "pc1")
        for ip in params.get("ips", []):
            docker_exec(f"{PREFIX}-{host}", "ip", "addr", "del", f"{ip}/24", "dev", "eth1", timeout=8)
        return True
    if kind == "SET_OSPF_TIMER":
        return False
    return False


def execute_action(action, params, incident=None, source="rule"):
    """Terjemahkan aksi tervalidasi ke perintah sendiri (tanpa shell AI)."""
    if action == "NONE":
        return True
    if action == "RAISE_COST":
        ok = raise_cost(params)
    elif action == "RESTORE_COST":
        ok = restore_cost(params)
    elif action == "RATE_LIMIT_IP":
        ok = rate_limit_ip(params.get("ip"), params.get("protocol", "icmp"))
    elif action == "RATE_LIMIT_SUBNET":
        ok = rate_limit_subnet(params.get("cidr"), params.get("protocol", "icmp"))
    elif action == "BLOCK_IP":
        ok = block_ip(params.get("ip"))
    elif action == "SET_OSPF_TIMER":
        ok = set_ospf_timer_action(
            params.get("router", "r1"),
            params.get("interface", "eth3"),
            int(params.get("hello", 1)),
            int(params.get("dead", 4)),
        )
    else:
        return False

    if ok and incident is not None:
        incident["aksi"] = action
        incident["params"] = params
        incident["action_applied"] = True
        incident["verify_cycles"] = 0
        entry = {}
        if action == "RAISE_COST":
            entry = dict(RULE_IP_CACHE.get("cost_action") or {})
        elif action == "RATE_LIMIT_IP":
            entry = dict(RULE_IP_CACHE.get("ip_action") or {})
        elif action == "RATE_LIMIT_SUBNET":
            entry = dict(RULE_IP_CACHE.get("subnet_action") or {})
        elif action == "BLOCK_IP":
            entry = dict(RULE_IP_CACHE.get("block_action") or {})
        elif action == "SET_OSPF_TIMER":
            entry = dict(RULE_IP_CACHE.get("timer_action") or {})
        if entry:
            entry.setdefault("installed_at", time.time())
            entry["incident_id"] = incident["id"]
            entry["incident_key"] = incident.get("key")
            duplicate = any(
                a.get("action") == entry.get("action")
                and a.get("params") == entry.get("params")
                and a.get("incident_id") == entry["incident_id"]
                for a in ACTIVE_ACTIONS
            )
            if not duplicate:
                ACTIVE_ACTIONS.append(entry)
                entry.setdefault("normal_cycles", 0)
                persist_actions()
        if source == "ai":
            append_event("AI_ACTION", f"aksi AI dieksekusi: {action} {json.dumps(params, ensure_ascii=False)}", "info", action, incident["id"] if incident else None)
        else:
            append_event("ACTION_APPLIED", f"aksi rule-based dieksekusi: {action} {json.dumps(params, ensure_ascii=False)}", "info", action, incident["id"] if incident else None)
    elif not ok:
        append_event(
            "ACTION_FAILED",
            f"aksi {action} gagal diterapkan {json.dumps(params or {}, ensure_ascii=False)}",
            "warning", action, incident["id"] if incident else None,
        )
    return ok


# ---------------------------------------------------------------- AI
def build_context(incident, metrics, routers, links):
    last_events = []
    if os.path.exists(EVENTS_FILE):
        try:
            with open(EVENTS_FILE) as f:
                lines = [line for line in f if line.strip()]
            last_events = [
                e for e in (json.loads(line) for line in lines)
                if e.get("event") != "CASE_INJECTED"
            ][-20:]
        except Exception:
            last_events = []

    def brief(name):
        rc, out, _ = docker_exec(f"{PREFIX}-{name}", "vtysh", "-c", "show ip ospf neighbor", timeout=8)
        return out[:1200] if rc == 0 else "tidak respons"

    bfd_out = vtysh("r1", "show bfd peers")[:800]
    err_out = ""
    rc, out, _ = docker_exec(f"{PREFIX}-r1", "vtysh", "-c", "show interface eth2", timeout=8)
    if rc == 0:
        for line in out.splitlines():
            if any(k in line.lower() for k in ("error", "drop", "input", "output")):
                err_out += line + "\n"
    err_out = err_out[:800] or "tidak ada error dilaporkan"

    events_text = "\n".join(
        f"- {e.get('time')} {e.get('event')}: {e.get('message')}" for e in last_events
    ) or "-"

    return f"""Konteks insiden {incident['id']} ({incident['jenis']})
Penyebab lokal: {incident['penyebab']}
Aksi rule-based: {incident.get('aksi', 'NONE')}
Latensi link r1-r3: {metrics.get('link_latency_ms')} ms (loss {metrics.get('link_loss_pct')}%)
Latensi end-to-end pc1->pc2: {metrics.get('e2e_latency_ms')} ms (loss {metrics.get('e2e_loss_pct')}%)
PPS r1 eth1: {metrics.get('pps_r1_eth1')}/s
PPS r3 eth1 (ke pc2): {metrics.get('pps_r3_eth1')}/s
Jalur aktif: {incident.get('active_path')}
Sumber IP teramatlihat di pc1/r1: {', '.join(metrics.get('source_ips', []))}
show ip ospf neighbor r1:
{brief('r1')}
show bfd peers r1 (ringkas):
{bfd_out}
Error interface r1 eth2:
{err_out}
20 event terakhir:
{events_text}
"""

GEMINI_PROMPT = """Anda engine AI untuk jaringan sekolah. Balas JSON saja, tanpa teks lain:
{"diagnosis": "...", "action": "<aksi>", "params": {...}, "alasan": "...", "keyakinan": 0.0}
Action whitelist: RAISE_COST, RESTORE_COST, RATE_LIMIT_IP, RATE_LIMIT_SUBNET, BLOCK_IP, SET_OSPF_TIMER, NONE.
Aturan: IP/subnet harus berasal dari sumber trafik yang terlihat di r1; interface harus ada; hello 1-10; dead 4-40; dead > hello; cost 1-65535. Jangan jalankan shell apa pun; hanya pilih aksi dan params. Alasan dalam bahasa Indonesia. keyakinan 0.0-1.0."""

_ai_lock = threading.Lock()


class GeminiError(Exception):
    pass


def _http_error_message(exc):
    """Ambil pesan error asli dari body respons HTTP Gemini (biar tidak cuma '404')."""
    try:
        raw = exc.read().decode("utf-8", "replace")
        try:
            msg = json.loads(raw).get("error", {}).get("message") or raw
        except Exception:
            msg = raw
    except Exception:
        msg = str(exc)
    return f"HTTP {getattr(exc, 'code', '?')}: {msg[:400]}"


def _gemini_text(data):
    """Ambil teks jawaban akhir; abaikan part 'thought' dari model reasoning."""
    candidates = data.get("candidates") or []
    if not candidates:
        reason = (data.get("promptFeedback") or {}).get("blockReason")
        raise GeminiError("respons tanpa kandidat" + (f" ({reason})" if reason else ""))
    cand = candidates[0]
    parts = (cand.get("content") or {}).get("parts") or []
    texts = [p.get("text", "") for p in parts if not p.get("thought") and p.get("text")]
    if not texts:
        texts = [p.get("text", "") for p in parts if p.get("text")]
    text = "".join(texts).strip()
    if not text:
        raise GeminiError(f"jawaban AI kosong (finishReason: {cand.get('finishReason') or '-'})")
    return text


def _extract_json_object(text):
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        rec = json.loads(text)
        if isinstance(rec, dict):
            return rec
    except Exception:
        pass
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise GeminiError("respons AI bukan JSON")
    try:
        rec = json.loads(text[start:end + 1])
    except Exception:
        raise GeminiError("JSON AI tidak valid")
    if not isinstance(rec, dict):
        raise GeminiError("JSON AI bukan object")
    return rec


def call_gemini(context, model):
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key:
        return None, "GEMINI_API_KEY kosong (set env atau tulis di file .env lalu restart agent)"
    model = (model or DEFAULT_GEMINI_MODEL).strip()
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    prompt = GEMINI_PROMPT + "\n\n" + context
    base_cfg = {
        "temperature": 0.2,
        "maxOutputTokens": 2048,
        "responseMimeType": "application/json",
    }

    def post(gen_cfg):
        payload = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": gen_cfg,
        }
        req = urllib.request.Request(
            url, data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json", "x-goog-api-key": key},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.load(resp)

    try:
        try:
            data = post(base_cfg)
        except urllib.error.HTTPError as exc:
            detail = _http_error_message(exc)
            # Model generasi baru bisa menolak parameter sampling lama;
            # coba sekali lagi tanpa temperature.
            if exc.code == 400 and "temperature" in detail.lower():
                data = post({k: v for k, v in base_cfg.items() if k != "temperature"})
            else:
                return None, f"Gemini gagal ({model}): {detail}"
        text = _gemini_text(data)
        rec = _extract_json_object(text)
    except GeminiError as exc:
        return None, f"Gemini gagal ({model}): {exc}"
    except urllib.error.HTTPError as exc:
        return None, f"Gemini gagal ({model}): {_http_error_message(exc)}"
    except Exception as exc:
        return None, f"Gemini gagal ({model}): {exc}"

    action = str(rec.get("action", "")).upper()
    params = rec.get("params") or {}
    if not isinstance(params, dict):
        return None, "params AI bukan object"
    try:
        confidence = float(rec.get("keyakinan", 0))
    except Exception:
        confidence = 0.0
    confidence = max(0.0, min(1.0, confidence))
    rec = {
        "diagnosis": str(rec.get("diagnosis", "")),
        "action": action if action in WHITELIST else "NONE",
        "params": params,
        "alasan": str(rec.get("alasan", "")),
        "keyakinan": confidence,
    }
    return rec, None


IFACE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{1,14}$")


def _iface_exists(router, iface):
    if not IFACE_RE.match(str(iface or "")):
        return False
    return bool(vtysh(router, f"show ip ospf interface {iface}").strip())


def validate_ai_action(action, params, source_ips):
    """Validasi ketat sebelum saran AI dieksekusi (batasi blast radius)."""
    if action not in WHITELIST:
        return False, "aksi tidak di whitelist"
    if action == "NONE":
        return True, {}
    if not isinstance(params, dict):
        return False, "params bukan object"
    try:
        if action in ("RAISE_COST", "RESTORE_COST"):
            cost = int(params.get("cost", COST_HIGH if action == "RAISE_COST" else COST_NORMAL))
            if not 1 <= cost <= 65535:
                return False, "cost di luar 1-65535"
            iface = str(params.get("interface", "eth2"))
            routers = params.get("routers", ["r1", "r3"])
            if not isinstance(routers, list) or not routers:
                return False, "routers harus list tidak kosong"
            if any(not isinstance(r, str) or r not in ROUTERS for r in routers):
                return False, "router tidak dikenal (hanya r1, r2, r3)"
            routers = list(dict.fromkeys(routers))
            for router in routers:
                if not _iface_exists(router, iface):
                    return False, f"interface {iface} tidak ada di {router}"
            return True, {"routers": routers, "interface": iface, "cost": cost}
        if action in ("RATE_LIMIT_IP", "BLOCK_IP"):
            ip = params.get("ip") or params.get("source_ip")
            if not ip or ip not in source_ips:
                return False, "IP bukan sumber trafik yang terlihat di r1"
            try:
                ipaddress.ip_address(ip)
            except ValueError:
                return False, "format IP tidak valid"
            if action == "RATE_LIMIT_IP":
                proto = str(params.get("protocol", "icmp")).lower()
                if proto not in PROTOCOLS:
                    return False, "protokol harus icmp/udp/tcp"
                return True, {"ip": ip, "protocol": proto}
            return True, {"ip": ip}
        if action == "RATE_LIMIT_SUBNET":
            cidr = params.get("cidr") or params.get("subnet")
            if not cidr:
                return False, "subnet tidak diisi"
            net = ipaddress.ip_network(cidr, strict=False)
            if net.version != 4 or net.prefixlen < 24:
                return False, "subnet terlalu luas (minimal /24)"
            if not any(ipaddress.ip_address(ip) in net for ip in source_ips):
                return False, "subnet tidak memuat sumber trafik yang terlihat"
            proto = str(params.get("protocol", "icmp")).lower()
            if proto not in PROTOCOLS:
                return False, "protokol harus icmp/udp/tcp"
            return True, {"cidr": str(net), "protocol": proto}
        if action == "SET_OSPF_TIMER":
            router = str(params.get("router", "r1"))
            if router not in ROUTERS:
                return False, "router tidak dikenal (hanya r1, r2, r3)"
            iface = str(params.get("interface", "eth3"))
            if not _iface_exists(router, iface):
                return False, f"interface {iface} tidak ada di {router}"
            hello = int(params.get("hello", 1))
            dead = int(params.get("dead", 4))
            if not 1 <= hello <= 10 or not 4 <= dead <= 40 or dead <= hello:
                return False, "timer tidak valid (hello 1-10, dead 4-40, dead>hello)"
            return True, {"router": router, "interface": iface, "hello": hello, "dead": dead}
    except Exception as exc:
        return False, str(exc)
    return False, "aksi tidak valid"


def ai_worker(incident, metrics, routers, links):
    append_event("AI_CALLED", f"mengirim konteks insiden {incident['id']} ke Gemini", "info", None, incident["id"])
    context = build_context(incident, metrics, routers, links)
    rec, err = call_gemini(context, load_config().get("gemini_model", DEFAULT_GEMINI_MODEL))
    if not any(i is incident for i in ACTIVE_INCIDENTS.values()):
        return  # insiden sudah ditutup/reset selagi menunggu jawaban AI
    if rec is None:
        append_event("AI_UNAVAILABLE", f"Gemini tidak tersedia ({err}); memakai aturan lokal", "warning", None, incident["id"])
        incident["ai_recommendation"] = None
        incident["ai_source"] = "unavailable"
        return
    ok, reason = validate_ai_action(rec["action"], rec["params"], metrics.get("source_ips", []))
    if not ok:
        append_event("AI_UNAVAILABLE", f"respons AI ditolak: {reason}; memakai aturan lokal", "warning", None, incident["id"])
        incident["ai_recommendation"] = None
        incident["ai_source"] = "unavailable"
        return
    if ok and rec["action"] != "NONE" and reason:
        rec = dict(rec, params=reason)
    incident["ai_recommendation"] = rec
    incident["ai_source"] = "llm"
    append_event(
        "AI_DECISION",
        f"diagnosis: {rec['diagnosis']} | aksi: {rec['action']} {json.dumps(rec['params'], ensure_ascii=False)} | "
        f"alasan: {rec['alasan']} | keyakinan: {rec['keyakinan']:.2f}",
        "info", rec["action"], incident["id"],
    )


# ---------------------------------------------------------------- runtime
ACTIVE_ACTIONS = []
INCIDENTS = []
# Insiden yang sedang ditangani, per kunci jenis masalah. Jumlahnya bebas:
# masalah boleh datang satu, beberapa sekaligus, atau menyusul di tengah
# penanganan masalah lain. Satu insiden manual/expired tidak memblokir
# insiden lain.
ACTIVE_INCIDENTS = {}
INCIDENT_SEQ = 0
LINK_DOWN_STREAK = 0
PREV_COUNTERS = None
HISTORY = []
LAST_METRICS = {}
LAST_ROUTERS = {}
LAST_LINKS = {}
AI_THREADS = {}
# Anti-flap: signature aksi -> timestamp kapan boleh dipasang lagi.
ACTION_COOLDOWN = {}


def action_signature(action, params):
    try:
        return action + ":" + json.dumps(params or {}, sort_keys=True)
    except Exception:
        return str(action)


def is_cooling_down(signature):
    until = ACTION_COOLDOWN.get(signature)
    if until is None:
        return False
    if time.time() >= until:
        ACTION_COOLDOWN.pop(signature, None)
        return False
    return True


def set_action_cooldown(action, inc, cooldown_s):
    """Pasang cooldown untuk signature aksi yang baru dicabut (anti-flap)."""
    params = (inc or {}).get("params") or action.get("params") or {}
    ACTION_COOLDOWN[action_signature(action.get("action"), params)] = time.time() + cooldown_s


def public_incident(inc):
    return {
        "id": inc["id"],
        "key": inc.get("key"),
        "waktu": inc["waktu"],
        "jenis": inc["jenis"],
        "penyebab": inc["penyebab"],
        "aksi": inc.get("aksi", "NONE"),
        "approved_by": inc.get("approved_by"),
        "status": inc["status"],
        "mttr": inc.get("mttr"),
    }


def new_incident_id():
    global INCIDENT_SEQ
    INCIDENT_SEQ += 1
    # ID harus unik lintas restart: ambil nomor terbesar yang pernah tercatat
    # di knowledge.db / memori supaya tidak menimpa histori lama (PRIMARY KEY id).
    mem_max = 0
    for item in INCIDENTS:
        match = re.match(r"INC-(\d+)$", str(item.get("id", "")))
        if match:
            mem_max = max(mem_max, int(match.group(1)))
    highest = max(knowledge_next_incident_seq(), mem_max)
    if highest >= INCIDENT_SEQ:
        INCIDENT_SEQ = highest + 1
    return f"INC-{INCIDENT_SEQ:04d}"


def incident_actions(inc):
    """Aksi aktif milik satu insiden (bukan aksi insiden lain)."""
    return [a for a in ACTIVE_ACTIONS if a.get("incident_id") == inc["id"]]


def create_incident(key, jenis, penyebab, action, params, manual, confidence, metrics, active_path, cfg=None):
    cfg = cfg or load_config()
    action = knowledge_preferred_action(jenis, action, cfg)
    if action in cfg.get("manual", set()):
        manual = True
    inc = {
        "id": new_incident_id(),
        "key": key,
        "waktu": iso(time.time()),
        "created_ts": time.time(),
        "jenis": jenis,
        "penyebab": penyebab,
        "aksi": action,
        "params": params,
        "manual": manual,
        "approved_by": None,
        "status": "TERDETEKSI",
        "mttr": None,
        "verify_cycles": 0,
        "attempts": 0,
        "last_attempt_ts": time.time(),
        "action_applied": action == "NONE",
        "attack_pps": max(
            metrics.get("pps_r3_eth1") or 0,
            metrics.get("pps_r1_eth1") or 0,
            metrics.get("pps_r1_eth4") or 0,
            metrics.get("pps_r1_eth5") or 0,
        ),
        "baseline_e2e_ms": metrics.get("e2e_latency_ms"),
        "baseline_pps": metrics.get("pps_r3_eth1") or 0,
        "verify_failed_reported": False,
        "active_path": active_path,
        "ai_recommendation": None,
        "ai_source": None,
    }
    INCIDENTS.append(inc)
    del INCIDENTS[:-50]
    ACTIVE_INCIDENTS[key] = inc
    knowledge_record_incident(inc)

    detect_events = {
        "LINK_DOWN": "LINK_DOWN_DETECTED",
        "SLOW_LINK": "SLOW_LINK_DETECTED",
        "FLOOD_IP": "FLOOD_DETECTED",
        "FLOOD_SUBNET": "FLOOD_DETECTED",
        "TIMER_MISMATCH": "TIMER_MISMATCH_DETECTED",
        "BACKUP_DEGRADED": "BACKUP_DEGRADED_DETECTED",
    }
    detect_event = detect_events.get(jenis)
    if detect_event:
        append_event(
            detect_event,
            f"insiden {inc['id']} terdeteksi: {penyebab}",
            "warning", action, inc["id"],
        )

    if action != "NONE":
        sig = action_signature(action, params)
        if manual:
            ensure_approval(inc, action, params, cfg["approval_wait_s"])
            inc["status"] = "MENUNGGU_APPROVAL"
        elif is_cooling_down(sig):
            inc["status"] = "MENUNGGU_COOLDOWN"
            inc["cooldown_until"] = ACTION_COOLDOWN[sig]
        else:
            ok = execute_action(action, params, inc, source="rule")
            inc["status"] = "MEMINDAH" if ok else "TERDETEKSI"
            if ok and jenis == "FLOOD_SUBNET":
                host = params.get("host", "pc1")
                default_ip = DEFAULT_PC_IP.get(host, "10.0.1.2")
                aliases = [
                    ip for ip in (metrics.get("source_ips") or [])
                    if ip not in STATIC_IPS and ip != default_ip
                ]
                if aliases:
                    ACTIVE_ACTIONS.append({
                        "action": "REMOVE_ALIASES",
                        "incident_id": inc["id"],
                        "incident_key": key,
                        "params": {"ips": aliases, "host": host},
                        "undo": f"ip addr del {' '.join(aliases)} dev eth1 di {host}",
                        "installed_at": time.time(),
                        "persistent": False,
                        "normal_cycles": 0,
                    })
                    persist_actions()

    t = threading.Thread(target=ai_worker, args=(inc, metrics, LAST_ROUTERS, LAST_LINKS), daemon=True)
    AI_THREADS[inc["id"]] = t
    t.start()
    return inc


def e2e_probes_ok(metrics, cfg=None, threshold=None):
    """SLO end-to-end dari semua probe yang tersedia (pc1, pc3, pc4)."""
    cfg = cfg or load_config()
    thr = threshold if threshold is not None else cfg.get("latency_threshold_ms", LAT_THRESHOLD_MS)
    probes = (
        ("e2e_latency_ms", "e2e_loss_pct"),
        ("e2e_pc3_latency_ms", "e2e_pc3_loss_pct"),
        ("e2e_pc4_latency_ms", "e2e_pc4_loss_pct"),
    )
    seen = False
    ok = True
    for lat_key, loss_key in probes:
        if lat_key not in metrics:
            continue
        seen = True
        lat = metrics.get(lat_key)
        loss = metrics.get(loss_key, 100.0 if lat is None else 0.0)
        if lat is None or (loss or 0) >= 5 or lat >= thr:
            ok = False
    if not seen:
        return False
    return ok


def backup_path_ok(metrics, cfg=None):
    """True bila semua probe jalur cadangan yang tersedia sehat (latensi & loss)."""
    cfg = cfg or load_config()
    thr = float(cfg.get("backup_latency_threshold_ms", cfg.get("latency_threshold_ms", LAT_THRESHOLD_MS)))
    pairs = (
        ("backup1_latency_ms", "backup1_loss_pct"),
        ("backup2_latency_ms", "backup2_loss_pct"),
    )
    seen = False
    for lat_k, loss_k in pairs:
        if lat_k not in metrics:
            continue
        seen = True
        lat = metrics.get(lat_k)
        loss = metrics.get(loss_k)
        if lat is None or (loss is not None and loss >= 5) or lat > thr:
            return False
    return True if seen else True


def flood_recovered_limit(inc, cfg):
    thr = cfg.get("pps_flood_threshold", PPS_FLOOD_THRESHOLD)
    return max(thr * 3, (inc.get("attack_pps") or 0) * 0.5)


def health_ok(inc, metrics, cfg=None):
    cfg = cfg or load_config()
    recovery_thr = recovery_threshold(cfg)
    e2e_ok = e2e_probes_ok(metrics, cfg, recovery_thr)
    if inc["jenis"] in ("LINK_DOWN", "SLOW_LINK"):
        # Tujuan aksinya: trafik tidak lagi lewat link bermasalah. Latensi
        # e2e saja tidak cukup adil saat ada insiden lain bersamaan (flood
        # bisa menaikkan e2e walau route sudah pindah ke jalur cadangan).
        return e2e_ok or str(metrics.get("active_path", "")).startswith("cadangan")
    if inc["jenis"] == "UNKNOWN_ANOMALY":
        return e2e_ok
    if inc["jenis"] in ("FLOOD_IP", "FLOOD_SUBNET"):
        limit = flood_recovered_limit(inc, cfg)
        pps = metrics.get("pps_r3_eth1") or 0
        return pps < limit
    if inc["jenis"] == "BACKUP_DEGRADED":
        return backup_path_ok(metrics, cfg)
    if inc["jenis"] == "TIMER_MISMATCH":
        t1 = ospf_timers("r1", "eth3")
        t2 = ospf_timers("r2", "eth1")
        timers_ok = t1 and t2 and t1 == t2
        return timers_ok and neighbor_full("r1", "10.0.12.2")
    return False


def primary_link_ok(metrics, cfg=None):
    cfg = cfg or load_config()
    thr = recovery_threshold(cfg)
    return (
        metrics.get("link_latency_ms") is not None
        and metrics["link_latency_ms"] < thr
        and metrics.get("link_loss_pct", 100) < 5
    )


def ingress_attack_active(metrics, cfg, iface=None):
    thr = cfg.get("pps_flood_threshold", PPS_FLOOD_THRESHOLD)
    if iface in PPS_KEY_BY_IFACE:
        keys = [PPS_KEY_BY_IFACE[iface]]
    else:
        keys = list(PPS_KEY_BY_IFACE.values())
    return any((metrics.get(k) or 0) > thr for k in keys)


def undo_condition(action, metrics, inc, cfg=None):
    cfg = cfg or load_config()
    kind = action.get("action")
    action_params = action.get("params") or {}
    inc_params = (inc or {}).get("params") or {}
    iface = action_params.get("iface") or inc_params.get("iface")
    attack_still_active = ingress_attack_active(metrics, cfg, iface)
    if kind == "RAISE_COST":
        return primary_link_ok(metrics, cfg) and e2e_probes_ok(metrics, cfg, recovery_threshold(cfg))
    if kind in ("RATE_LIMIT_IP", "RATE_LIMIT_SUBNET", "BLOCK_IP"):
        if attack_still_active:
            return False
        return (metrics.get("pps_r3_eth1") or 0) < flood_recovered_limit(inc or {}, cfg)
    if kind == "REMOVE_ALIASES":
        if attack_still_active:
            return False
        return (metrics.get("pps_r3_eth1") or 0) < flood_recovered_limit(inc or {}, cfg)
    if kind == "SET_OSPF_TIMER":
        p = action.get("params", {})
        router = p.get("router", "r1")
        iface = p.get("interface", "eth3")
        target = (int(p.get("hello", 1)), int(p.get("dead", 4)))
        return ospf_timers(router, iface) == target and neighbor_full("r1", "10.0.12.2")
    return False


def action_effect_active(action):
    kind = action.get("action")
    params = action.get("params", {})
    if kind == "RAISE_COST":
        iface = params.get("interface", "eth2")
        routers = params.get("routers", ["r1", "r3"])
        return any(
            (cost := ospf_cost(r, iface)) is not None and cost != COST_NORMAL
            for r in routers
        )
    if kind == "RATE_LIMIT_IP":
        return rule_exists(ip_rule_spec(params.get("ip"), params.get("protocol", "icmp")))
    if kind == "RATE_LIMIT_SUBNET":
        accept, drop = subnet_rules(params.get("cidr"), params.get("protocol", "icmp"))
        return rule_exists(accept) or rule_exists(drop)
    if kind == "BLOCK_IP":
        return rule_exists(["-s", params.get("ip"), "-j", "DROP"])
    if kind == "REMOVE_ALIASES":
        host = params.get("host", "pc1")
        rc, out, _ = docker_exec(f"{PREFIX}-{host}", "ip", "addr", "show", "dev", "eth1", timeout=8)
        return any(ip in (out or "") for ip in params.get("ips", []))
    if kind == "SET_OSPF_TIMER":
        p = action.get("params", {})
        return ospf_timers(p.get("router", "r1"), p.get("interface", "eth3")) == (
            int(p.get("hello", 1)), int(p.get("dead", 4)))
    return True


def undo_old_actions(metrics, cfg=None):
    cfg = cfg or load_config()
    changed = False
    interval = cfg.get("interval_s", INTERVAL)
    ttl_cycles = cfg.get("action_ttl_cycles", 900)
    cooldown_s = cfg.get("cooldown_cycles", 10) * interval
    for action in list(ACTIVE_ACTIONS):
        kind = action.get("action")
        if action.get("persistent") and kind != "SET_OSPF_TIMER":
            continue
        inc = next(
            (i for i in INCIDENTS if i["id"] == action.get("incident_id")), {}
        )
        # TTL: aksi sementara tidak boleh menggantung selamanya (mis. sisa restart).
        age = time.time() - float(action.get("installed_at") or time.time())
        if kind != "SET_OSPF_TIMER" and ttl_cycles > 0 and age > ttl_cycles * interval:
            if action_effect_active(action):
                remove_action(action)
            if not action_effect_active(action):
                ACTIVE_ACTIONS.remove(action)
                changed = True
                set_action_cooldown(action, inc, cooldown_s)
                append_event(
                    "ACTION_EXPIRED",
                    f"aksi {kind} dicabut otomatis karena melewati TTL {ttl_cycles} siklus",
                    "warning", kind, inc.get("id"),
                )
            continue
        if undo_condition(action, metrics, inc, cfg):
            action["normal_cycles"] = action.get("normal_cycles", 0) + 1
            if action["normal_cycles"] >= cfg["restore_cycles"]:
                if kind == "SET_OSPF_TIMER":
                    # Konfigurasi timer permanen; hanya catatannya yang dilepas.
                    ACTIVE_ACTIONS.remove(action)
                    changed = True
                    append_event(
                        "ACTION_REMOVED",
                        f"aksi SET_OSPF_TIMER dilepas dari daftar aktif setelah {cfg['restore_cycles']} siklus normal (timer tetap terpasang, tidak dicabut)",
                        "info", kind, inc.get("id"),
                    )
                    continue
                if action_effect_active(action):
                    remove_action(action)
                if not action_effect_active(action):
                    ACTIVE_ACTIONS.remove(action)
                    changed = True
                    set_action_cooldown(action, inc, cooldown_s)
                    append_event(
                        "ACTION_REMOVED",
                        f"aksi {kind} dicabut setelah {cfg['restore_cycles']} siklus normal",
                        "info", kind, inc.get("id"),
                    )
        else:
            action["normal_cycles"] = 0
    if changed:
        persist_actions()


def reconcile_startup_actions():
    """Adopsi aksi yang masih terpasang di perangkat setelah agent restart.

    Sebelumnya restart membuat agent lupa aksi yang sudah terpasang (cost
    tinggi / rule iptables tetap ada) sehingga tidak pernah dicabut. Sekarang
    aksi lama diadopsi dan akan dicabut saat jaringan kembali normal.
    """
    data = read_json(RUNTIME_FILE, {"actions": []})
    actions = data.get("actions") if isinstance(data, dict) else []
    adopted = 0
    for action in actions or []:
        if not isinstance(action, dict) or not action.get("action"):
            continue
        try:
            active = action_effect_active(action)
        except Exception:
            active = False
        if active:
            action.setdefault("normal_cycles", 0)
            action.setdefault("installed_at", time.time())
            ACTIVE_ACTIONS.append(action)
            adopted += 1
    if adopted:
        append_event(
            "ACTION_RECONCILED",
            f"{adopted} aksi lama masih terpasang dan diadopsi setelah restart; akan dicabut saat jaringan pulih",
            "warning",
        )
    persist_actions()
    return adopted


def execute_ai_action(inc, rec, cfg):
    action = rec["action"]
    params = rec.get("params") or {}
    if action == "NONE":
        return True
    if action in cfg.get("manual", set()):
        ensure_approval(inc, action, params, cfg["approval_wait_s"])
        inc["status"] = "MENUNGGU_APPROVAL"
        return False
    if is_cooling_down(action_signature(action, params)):
        return False
    ok = execute_action(action, params, inc, source="ai")
    if ok:
        inc["attempts"] += 1
        inc["verify_cycles"] = 0
        inc["action_applied"] = True
    return ok


def escalate(inc, cfg):
    inc["status"] = "CRITICAL"
    if inc.get("action_applied") and inc.get("aksi") not in (None, "NONE"):
        knowledge_record_action(inc.get("jenis"), inc.get("aksi"), False)
    append_event(
        "ESCALATED",
        f"insiden {inc['id']} maksimal {cfg['max_attempts']} percobaan gagal; eskalasi ke operator",
        "danger", None, inc["id"],
    )


def find_incident(incident_id):
    for inc in ACTIVE_INCIDENTS.values():
        if inc.get("id") == incident_id:
            return inc
    return next((i for i in INCIDENTS if i.get("id") == incident_id), None)


def handle_approvals(cfg):
    """Proses approval dashboard dengan file lock (aman terhadap dashboard.py)."""
    lock = APPROVALS_FILE + ".lock"
    locked = acquire_file_lock(lock)
    try:
        data = load_approvals()
        changed = False
        now = time.time()
        for item in data.get("approvals", []):
            inc = find_incident(item.get("id"))
            if item.get("status") == "pending" and now > float(item.get("expires_at", 0)):
                item["status"] = "expired"
                changed = True
                if inc:
                    inc["status"] = "EXPIRED"
                    append_event(
                        "APPROVAL_EXPIRED",
                        f"approval {item.get('action')} pada {item.get('id')} kedaluwarsa; aksi tidak dijalankan",
                        "warning", item.get("action"), item.get("id"),
                    )
            elif item.get("status") == "approved" and not item.get("executed"):
                if now > float(item.get("expires_at", 0)):
                    item["status"] = "expired"
                    changed = True
                    if inc:
                        inc["status"] = "EXPIRED"
                        append_event(
                            "APPROVAL_EXPIRED",
                            f"approval {item.get('action')} pada {item.get('id')} sudah kedaluwarsa ketika disetujui; aksi tidak dijalankan",
                            "warning", item.get("action"), item.get("id"),
                        )
                    continue
                if inc is None:
                    item["status"] = "expired"
                    changed = True
                    append_event(
                        "APPROVAL_EXPIRED",
                        f"approval {item.get('action')} pada {item.get('id')} tidak punya insiden aktif; aksi tidak dijalankan",
                        "warning", item.get("action"), item.get("id"),
                    )
                    continue
                # Insiden bisa saja menunggu approval karena saran AI (bukan
                # karena inc["manual"]), jadi patokannya status insiden.
                if inc.get("status") == "MENUNGGU_APPROVAL":
                    ok = execute_action(item.get("action"), item.get("params") or {}, inc, source="ai")
                    changed = True
                    if ok:
                        item["executed"] = True
                        inc["approved_by"] = "dashboard"
                        inc["status"] = "MEMINDAH"
                        inc["action_applied"] = True
                        inc["verify_cycles"] = 0
                        inc["attempts"] += 1
                else:
                    item["status"] = "expired"
                    changed = True
                    append_event(
                        "APPROVAL_EXPIRED",
                        f"approval {item.get('action')} pada {item.get('id')} tidak relevan lagi (insiden berstatus {inc.get('status')}); aksi tidak dijalankan",
                        "warning", item.get("action"), item.get("id"),
                    )
            elif item.get("status") == "dismissed":
                item["status"] = "expired"
                changed = True
                if inc:
                    inc["status"] = "EXPIRED"
                    append_event(
                        "APPROVAL_EXPIRED",
                        f"approval {item.get('action')} pada {item.get('id')} dibatalkan",
                        "warning", item.get("action"), item.get("id"),
                    )
        if changed:
            save_approvals(data)
    finally:
        if locked:
            release_file_lock(lock)


def pending_approval_for(inc):
    if not inc:
        return None
    data = load_approvals()
    for item in data.get("approvals", []):
        if item.get("id") == inc["id"] and item.get("status") == "pending":
            return {
                "id": item["id"],
                "action": item.get("action"),
                "params": item.get("params"),
                "expires_at": item.get("expires_at"),
            }
    return None


def verify_incident(inc, metrics, cfg):
    if inc["status"] == "TERPULIH":
        # Sudah pulih tapi gejala memburuk lagi selagi aksinya masih
        # terpasang: buka lagi insiden yang sama, jangan buat insiden baru.
        if inc.get("action_applied") and not health_ok(inc, metrics, cfg):
            inc["status"] = "MEMINDAH"
            inc["verify_cycles"] = 0
            inc["verify_failed_reported"] = False
        return
    if inc["status"] in ("MENUNGGU_APPROVAL", "EXPIRED", "ROLLED_BACK"):
        return
    if inc["status"] == "MENUNGGU_COOLDOWN":
        sig = action_signature(inc.get("aksi"), inc.get("params"))
        if not is_cooling_down(sig):
            ok = execute_action(inc["aksi"], inc.get("params") or {}, inc, source="rule")
            inc["status"] = "MEMINDAH" if ok else "TERDETEKSI"
            if ok:
                inc["attempts"] += 1
                inc.pop("cooldown_until", None)
        return
    if not inc.get("action_applied"):
        if inc.get("manual") or inc.get("aksi") in (None, "NONE"):
            return
        if time.time() - inc.get("last_attempt_ts", 0) < 4:
            return
        inc["last_attempt_ts"] = time.time()
        inc["attempts"] += 1
        if inc["attempts"] > cfg["max_attempts"]:
            escalate(inc, cfg)
            return
        if execute_action(inc["aksi"], inc.get("params") or {}, inc, source="rule"):
            inc["status"] = "MEMINDAH"
        return

    inc["verify_cycles"] += 1
    if health_ok(inc, metrics, cfg):
        if inc["verify_cycles"] >= cfg["verify_cycles"]:
            inc["status"] = "TERPULIH"
            inc["mttr"] = round(time.time() - inc["created_ts"], 1)
            if inc.get("aksi") not in (None, "NONE"):
                knowledge_record_action(inc.get("jenis"), inc.get("aksi"), True)
            knowledge_record_incident(inc)
            append_event(
                "VERIFIED_HEALED",
                f"insiden {inc['id']} pulih setelah {inc['verify_cycles']} siklus verifikasi (MTTR {inc['mttr']} dtk)",
                "info", inc.get("aksi"), inc["id"],
            )
            # Insiden tetap di daftar aktif selama gejalanya masih ada atau
            # aksinya masih terpasang, supaya tidak terdeteksi ulang sebagai
            # insiden baru. reconcile_incidents() yang menutupnya.
        return

    if inc["verify_cycles"] < cfg["verify_cycles"]:
        return

    thr_pps = float(cfg.get("pps_flood_threshold", PPS_FLOOD_THRESHOLD))
    baseline_e2e = inc.get("baseline_e2e_ms")
    baseline_pps = inc.get("baseline_pps") or 0
    e2e = metrics.get("e2e_latency_ms")
    pps = metrics.get("pps_r3_eth1") or 0
    worse = False
    if baseline_e2e and e2e and e2e > baseline_e2e * 1.5:
        worse = True
    if baseline_pps > thr_pps and pps > baseline_pps * 1.5:
        worse = True
    other_active = any(
        i["id"] != inc["id"] and i["status"] not in ("TERPULIH", "EXPIRED")
        for i in ACTIVE_INCIDENTS.values()
    )
    if worse and not other_active:
        # Rollback hanya aksi milik insiden ini; aksi insiden lain yang
        # sedang ditangani paralel tidak ikut dicabut.
        for action in list(incident_actions(inc)):
            if action.get("persistent"):
                continue
            remove_action(action)
            if action in ACTIVE_ACTIONS:
                ACTIVE_ACTIONS.remove(action)
        persist_actions()
        inc["status"] = "ROLLED_BACK"
        inc["attempts"] += 1
        if inc.get("aksi") not in (None, "NONE"):
            knowledge_record_action(inc.get("jenis"), inc.get("aksi"), False)
        append_event(
            "ROLLED_BACK",
            f"aksi {inc.get('aksi')} memperburuk kondisi; perubahan dibatalkan",
            "warning", inc.get("aksi"), inc["id"],
        )
        if inc["attempts"] >= cfg["max_attempts"]:
            escalate(inc, cfg)
        return

    if not inc.get("verify_failed_reported"):
        inc["verify_failed_reported"] = True
        append_event(
            "VERIFY_FAILED",
            f"verifikasi {cfg['verify_cycles']} siklus belum pulih untuk {inc['id']}",
            "warning", inc.get("aksi"), inc["id"],
        )

    rec = inc.get("ai_recommendation")
    if rec and rec.get("action") not in (None, "NONE") and rec["action"] != inc.get("aksi"):
        if rec["action"] in cfg.get("manual", set()):
            ensure_approval(inc, rec["action"], rec.get("params") or {}, cfg["approval_wait_s"])
            inc["status"] = "MENUNGGU_APPROVAL"
            return
        if execute_ai_action(inc, rec, cfg):
            return

    if inc["status"] == "MENUNGGU_APPROVAL":
        return

    # Aksi NONE berarti tidak ada aksi yang bisa diulang; jangan menaikkan
    # attempts berulang-ulang sampai eskalasi palsu (LINK_DOWN menunggu
    # OSPF/BFD dan BACKUP_DEGRADED hanya dipantau).
    if inc.get("aksi") in (None, "NONE"):
        return

    inc["attempts"] += 1
    if inc["attempts"] >= cfg["max_attempts"]:
        escalate(inc, cfg)
    else:
        current = inc.get("aksi")
        if current and current not in cfg.get("manual", set()):
            if execute_action(current, inc.get("params") or {}, inc, source="rule"):
                inc["verify_cycles"] = 0


def detect_issues(metrics, routers, cfg=None):
    """Pindai semua gejala, kembalikan SEMUA masalah yang terdeteksi.

    Agent tidak tahu masalah apa yang akan datang atau berapa banyak, jadi
    fungsi ini tidak berhenti di masalah pertama dan tidak memakai antrean
    prioritas. Hasilnya daftar (key, info); key dipakai untuk mengenali
    insiden yang sama di siklus berikutnya supaya tidak dibuat dobel.
    Semua ambang dibaca dari cfg (agent_config.json), bukan konstanta mati.
    """
    global LINK_DOWN_STREAK
    cfg = cfg or load_config()
    thr_lat = float(cfg.get("latency_threshold_ms", LAT_THRESHOLD_MS))
    thr_pps = float(cfg.get("pps_flood_threshold", PPS_FLOOD_THRESHOLD))
    thr_backup = float(cfg.get("backup_latency_threshold_ms", thr_lat))
    issues = []
    pps_r3 = metrics.get("pps_r3_eth1") or 0
    pps_r1 = max(
        metrics.get("pps_r1_eth1") or 0,
        metrics.get("pps_r1_eth4") or 0,
        metrics.get("pps_r1_eth5") or 0,
    )
    flood = pps_r3 > thr_pps or pps_r1 > thr_pps
    target = flood_target(metrics, cfg) if flood else None
    source_ips = metrics.get("source_ips") or ["10.0.1.2"]

    r1_route = routers.get("r1", {}).get("routes", {}).get("10.0.2.2")
    route_backup = bool(r1_route and (r1_route.get("nexthop"), r1_route.get("iface")) == ("10.0.12.2", "eth3"))
    if metrics.get("link_latency_ms") is None:
        LINK_DOWN_STREAK += 1
    else:
        LINK_DOWN_STREAK = 0

    # Timer OSPF tidak cocok: manual (approval), tapi tidak memblokir
    # penanganan masalah lain yang muncul bersamaan.
    t1 = ospf_timers("r1", "eth3")
    t2 = ospf_timers("r2", "eth1")
    timer_mismatch = bool(t1 and t2 and t1 != t2)
    if timer_mismatch and not neighbor_full("r1", "10.0.12.2"):
        if t1 == (10, 40) and t2 == (1, 4):
            target_router, target_iface = "r1", "eth3"
        elif t2 == (10, 40) and t1 == (1, 4):
            target_router, target_iface = "r2", "eth1"
        else:
            target_router, target_iface = "r1", "eth3"
        issues.append(("TIMER_MISMATCH", {
            "jenis": "TIMER_MISMATCH",
            "penyebab": f"timer OSPF tidak cocok r1 eth3 {t1[0]}/{t1[1]} vs r2 eth1 {t2[0]}/{t2[1]}",
            "action": "SET_OSPF_TIMER",
            "params": {"router": target_router, "interface": target_iface, "hello": 1, "dead": 4},
            "manual": True,
        }))

    if flood:
        # Sumber banjir bisa pc1, pc3, atau pc4 (bukan hanya pc1); protokol
        # ditentukan dari counter ICMP/TCP/UDP tertinggi di r1.
        tgt = target or {
            "host": "pc1", "iface": "eth1", "ips": source_ips,
            "subnet": str(ipaddress.ip_network(f"{source_ips[0]}/24", strict=False)),
            "protocol": "icmp",
        }
        ips = tgt.get("ips") or source_ips
        if len(ips) > 1:
            issues.append(("FLOOD_SUBNET", {
                "jenis": "FLOOD_SUBNET",
                "penyebab": (
                    f"banjir {tgt['protocol']} dari banyak sumber "
                    f"({len(ips)} IP di {tgt['subnet']}, {tgt['host']})"
                ),
                "action": "RATE_LIMIT_SUBNET",
                "params": {"cidr": tgt["subnet"], "protocol": tgt["protocol"],
                           "host": tgt["host"], "iface": tgt["iface"]},
                "manual": False,
            }))
        elif "FLOOD_SUBNET" in ACTIVE_INCIDENTS and any(
                a.get("action") == "RATE_LIMIT_SUBNET"
                and a.get("incident_id") == ACTIVE_INCIDENTS["FLOOD_SUBNET"].get("id")
                for a in ACTIVE_ACTIONS):
            pass  # sudah tercakup rate-limit subnet yang masih terpasang
        else:
            issues.append(("FLOOD_IP", {
                "jenis": "FLOOD_IP",
                "penyebab": (
                    f"banjir {tgt['protocol']} dari sumber {ips[0]} "
                    f"({tgt['host']} {tgt['iface']})"
                ),
                "action": "RATE_LIMIT_IP",
                "params": {"ip": ips[0], "protocol": tgt["protocol"],
                           "host": tgt["host"], "iface": tgt["iface"]},
                "manual": False,
            }))

    link_latency = metrics.get("link_latency_ms")
    prediction = predict_slow_link(cfg) if link_latency is not None else None
    if link_latency is not None and link_latency > thr_lat:
        issues.append(("SLOW_LINK", {
            "jenis": "SLOW_LINK",
            "penyebab": f"latensi link r1-r3 {link_latency:.0f} ms > {thr_lat:.0f} ms",
            "action": "RAISE_COST",
            "params": {"interface": "eth2", "cost": COST_HIGH, "routers": ["r1", "r3"]},
            "manual": False,
        }))
    elif prediction:
        # Preventif: tren latensi naik konsisten dan diprediksi menembus
        # ambang dalam beberapa siklus, pindahkan trafik sebelum rusak.
        slope, cycles = prediction
        issues.append(("SLOW_LINK", {
            "jenis": "SLOW_LINK",
            "penyebab": (
                f"prediksi link r1-r3 memburuk: latensi {link_latency:.0f} ms "
                f"naik {slope:.0f} ms/siklus, menembus {thr_lat:.0f} ms dalam "
                f"~{cycles:.0f} siklus"
            ),
            "action": "RAISE_COST",
            "params": {"interface": "eth2", "cost": COST_HIGH, "routers": ["r1", "r3"]},
            "manual": False,
            "predicted": True,
        }))

    # Link utama mati terdeteksi dari ping link yang gagal, apa pun route-nya:
    # kalau route sudah pindah ke cadangan berarti redundansi bekerja, kalau
    # route kosong berarti jaringan benar-benar terputus (mis. link utama
    # mati selagi jalur cadangan juga bermasalah). Keduanya dicatat; aksi
    # pemulihannya sendiri oleh OSPF/BFD, agent memverifikasi hasil akhirnya.
    if LINK_DOWN_STREAK >= 2 and metrics.get("link_latency_ms") is None:
        penyebab = (
            "link utama r1-r3 mati dan trafik memakai jalur cadangan"
            if route_backup else
            "link utama r1-r3 mati dan belum ada route ke server ujian"
        )
        issues.append(("LINK_DOWN", {
            "jenis": "LINK_DOWN",
            "penyebab": penyebab,
            "action": "NONE",
            "params": {},
            "manual": False,
        }))

    # Pemantauan jalur cadangan: saat jalur utama sehat, jalur cadangan
    # (r1-r2 dan r2-r3) tetap dipantau. Kalau melemah, ini peringatan dini
    # sebelum failover berikutnya gagal. Tidak ada aksi otomatis (NONE);
    # agent mencatat, memverifikasi, dan mengeskalasi ke operator bila menetap.
    primary_ok = (
        link_latency is not None
        and (metrics.get("link_loss_pct") or 0) < 5
        and link_latency <= thr_lat
    )
    if primary_ok and not backup_path_ok(metrics, cfg):
        parts = []
        for name, lat_k, loss_k in (
            ("r1-r2", "backup1_latency_ms", "backup1_loss_pct"),
            ("r2-r3", "backup2_latency_ms", "backup2_loss_pct"),
        ):
            if lat_k not in metrics:
                continue
            lat, loss = metrics.get(lat_k), metrics.get(loss_k) or 0
            if lat is None or loss >= 5 or lat > thr_backup:
                parts.append(f"{name} {lat if lat is not None else 'timeout'} ms (loss {loss:.0f}%)")
        if parts:
            issues.append(("BACKUP_DEGRADED", {
                "jenis": "BACKUP_DEGRADED",
                "penyebab": "jalur cadangan terganggu saat jalur utama sehat: " + ", ".join(parts),
                "action": "NONE",
                "params": {},
                "manual": False,
            }))

    # Anomali tak dikenal: tidak cocok pola mana pun di atas, tapi jauh dari
    # baseline jaringan sendiri. Korelasi: kalau sudah ada insiden yang
    # menjelaskan gejalanya, jangan buat insiden duplikat. Aksi untuk yang
    # tidak dikenal tidak boleh nekat: usulkan aksi aman lewat approval.
    explained = {key for key, _ in issues} & {"FLOOD_IP", "FLOOD_SUBNET", "SLOW_LINK", "LINK_DOWN"}
    if not explained:
        e2e = metrics.get("e2e_latency_ms")
        loss = metrics.get("e2e_loss_pct") or 0
        pps = metrics.get("pps_r3_eth1") or 0
        e2e_z = BASELINES["e2e_latency_ms"].zscore(e2e)
        pps_z = BASELINES["pps_r3_eth1"].zscore(pps)
        reasons = []
        if loss >= 20 and link_latency is not None:
            reasons.append(f"packet loss e2e {loss:.0f}% padahal link utama hidup")
        link_explains = link_latency is not None and link_latency > 40
        if e2e is not None and e2e > 50 and e2e_z > 4 and not link_explains:
            reasons.append(f"latensi e2e {e2e:.0f} ms ({e2e_z:.0f}x simpangan dari baseline)")
        if 10 < pps <= thr_pps and pps_z > 4:
            reasons.append(f"PPS ke server {pps:.0f}/s jauh di atas baseline")
        if reasons:
            issues.append(("UNKNOWN_ANOMALY", {
                "jenis": "UNKNOWN_ANOMALY",
                "penyebab": "anomali tak dikenal: " + "; ".join(reasons),
                "action": "RAISE_COST",
                "params": {"interface": "eth2", "cost": COST_HIGH, "routers": ["r1", "r3"]},
                "manual": True,
            }))
    return issues


def expire_approvals(incident_id):
    """Tandai approval yang belum dieksekusi milik insiden sebagai expired."""
    lock = APPROVALS_FILE + ".lock"
    locked = acquire_file_lock(lock)
    try:
        data = load_approvals()
        changed = False
        for item in data.get("approvals", []):
            if incident_id not in (item.get("id"), item.get("incident_id")):
                continue
            if item.get("status") in ("pending", "approved") and not item.get("executed"):
                item["status"] = "expired"
                changed = True
        if changed:
            save_approvals(data)
    finally:
        if locked:
            release_file_lock(lock)


def reconcile_incidents(detected_keys):
    """Tutup insiden aktif yang gejalanya sudah hilang dan aksinya bersih.

    Insiden yang gejalanya masih ada tetap tinggal di daftar aktif apa pun
    statusnya (TERPULIH, EXPIRED, CRITICAL), supaya masalah yang sama tidak
    dibuat ulang tiap siklus dan approval tidak diminta berulang-ulang.
    Insiden lain tidak terpengaruh.
    """
    for key, inc in list(ACTIVE_INCIDENTS.items()):
        if key in detected_keys:
            continue
        if incident_actions(inc):
            continue
        if inc["status"] == "MENUNGGU_COOLDOWN":
            # Gejala hilang sebelum masa cooldown selesai: tidak perlu aksi.
            knowledge_record_incident(inc)
            del ACTIVE_INCIDENTS[key]
            append_event(
                "INCIDENT_CLOSED",
                f"insiden {inc['id']} ({inc['jenis']}) ditutup: gejala hilang sebelum aksi dipasang ulang",
                "info", inc.get("aksi"), inc["id"],
            )
            continue
        closing = inc["status"] in ("TERPULIH", "EXPIRED", "CRITICAL", "ROLLED_BACK",
                                    "MENUNGGU_APPROVAL") or (
            # TERDETEKSI yang aksinya belum terpasang = eksekusi gagal/tertunda.
            # TERDETEKSI dengan action_applied True (aksi NONE) masih diverifikasi.
            inc["status"] == "TERDETEKSI" and not inc.get("action_applied")
        )
        if closing:
            if inc["status"] == "MENUNGGU_APPROVAL":
                # Gejala hilang sebelum operator sempat klik: approval yang
                # masih menggantung dibatalkan supaya tidak dieksekusi pada
                # jaringan yang sudah sehat.
                expire_approvals(inc["id"])
            knowledge_record_incident(inc)
            del ACTIVE_INCIDENTS[key]
            append_event(
                "INCIDENT_CLOSED",
                f"insiden {inc['id']} ({inc['jenis']}) ditutup: gejala hilang, status akhir {inc['status']}",
                "info", inc.get("aksi"), inc["id"],
            )


def handle_cycle(metrics, routers, active_path, cfg):
    """Satu siklus keputusan: deteksi semua, tangani semua, verifikasi semua."""
    metrics = dict(metrics)
    metrics["active_path"] = active_path
    if metrics.get("link_latency_ms") is not None:
        LINK_LATENCY_HISTORY.append(metrics["link_latency_ms"])
    issues = detect_issues(metrics, routers, cfg)
    knowledge_record_sample(metrics, active_path)
    update_baselines(metrics, issues, cfg)
    detected_keys = set()
    for key, info in issues:
        detected_keys.add(key)
        if key not in ACTIVE_INCIDENTS:
            create_incident(
                key, info["jenis"], info["penyebab"], info["action"], info["params"],
                info["manual"], 0.8, metrics, active_path, cfg,
            )
    handle_approvals(cfg)
    for inc in list(ACTIVE_INCIDENTS.values()):
        verify_incident(inc, metrics, cfg)
    undo_old_actions(metrics, cfg)
    reconcile_incidents(detected_keys)
    return issues


def active_path_from_route(route):
    if not route:
        return "terputus"
    if (route.get("nexthop"), route.get("iface")) == ("10.0.13.2", "eth2"):
        return "utama (r1-r3)"
    if (route.get("nexthop"), route.get("iface")) == ("10.0.12.2", "eth3"):
        return "cadangan (r1-r2-r3)"
    return "lain"


def recent_events(limit=40):
    """Ambil event terakhir dari agent_events.jsonl untuk state/dashboard."""
    if not os.path.exists(EVENTS_FILE):
        return []
    try:
        with open(EVENTS_FILE) as f:
            lines = [line for line in f if line.strip()]
        events = []
        for line in lines[-limit:]:
            try:
                events.append(json.loads(line))
            except Exception:
                continue
        return events
    except Exception:
        return []


def build_state(metrics, routers, links):
    route = routers.get("r1", {}).get("routes", {}).get("10.0.2.2")
    active_path = active_path_from_route(route)
    latency = metrics.get("e2e_latency_ms")
    if latency is None:
        latency = metrics.get("link_latency_ms")
    pps = metrics.get("pps_r3_eth1") or 0

    active = list(ACTIVE_INCIDENTS.values())
    pending_list = [
        p for p in (pending_approval_for(inc) for inc in active) if p
    ]
    # Field lama (status/diagnosis/recommended_action/pending_approval)
    # dipertahankan untuk dashboard & CLI, isinya agregat semua insiden aktif.
    if active:
        diagnosis = "; ".join(inc["penyebab"] for inc in active)
        recommended = ", ".join(
            sorted({inc.get("aksi", "NONE") for inc in active})
        )
        confidence = max(
            (inc.get("ai_recommendation") or {}).get("keyakinan", 0.8)
            for inc in active
        )
        statuses = {inc["status"] for inc in active}
        if statuses & {"CRITICAL", "ESCALATED"}:
            status = "CRITICAL"
        elif "MENUNGGU_APPROVAL" in statuses:
            status = "MENUNGGU_APPROVAL"
        elif statuses - {"TERPULIH", "EXPIRED", "ROLLED_BACK"}:
            status = "TERGANGGU"
        elif "EXPIRED" in statuses:
            status = "EXPIRED"
        elif "ROLLED_BACK" in statuses:
            status = "ROLLED_BACK"
        else:
            status = "TERPULIH" if ACTIVE_ACTIONS else "NORMAL"
    else:
        diagnosis = "Normal"
        recommended = "NONE"
        confidence = 0.0
        status = "NORMAL"

    return {
        "status": status,
        "latency_ms": round(latency, 2) if latency is not None else None,
        "pps": round(pps, 2),
        "active_path": active_path,
        "confidence": round(confidence, 2),
        "diagnosis": diagnosis,
        "recommended_action": recommended,
        "pending_approval": pending_list[0] if pending_list else None,
        "pending_approvals": pending_list,
        "active_incidents": [public_incident(i) for i in active],
        "active_incident_count": len(active),
        "baseline": {k: v.describe() for k, v in BASELINES.items()},
        "knowledge": knowledge_summary(),
        "link_status": links,
        "incidents": [public_incident(i) for i in INCIDENTS[-50:]],
        "active_actions": ACTIVE_ACTIONS,
        "history": HISTORY[-60:],
        "events": recent_events(40),
    }


def write_state(metrics, routers, links):
    state = build_state(metrics, routers, links)
    write_json(STATE_FILE, state)
    return state


def clean_state():
    return {
        "status": "NORMAL",
        "latency_ms": None,
        "pps": 0,
        "active_path": "-",
        "confidence": 0,
        "diagnosis": "Normal",
        "recommended_action": "NONE",
        "pending_approval": None,
        "pending_approvals": [],
        "active_incidents": [],
        "active_incident_count": 0,
        "baseline": {},
        "knowledge": {"enabled": KNOWLEDGE_ENABLED},
        "link_status": {},
        "incidents": [],
        "active_actions": [],
        "history": [],
        "events": [],
    }


def reset_runtime():
    global PREV_COUNTERS, HISTORY, LINK_DOWN_STREAK, INCIDENT_SEQ
    ACTIVE_INCIDENTS.clear()
    LINK_LATENCY_HISTORY.clear()
    INCIDENT_SEQ = 0
    PREV_COUNTERS = None
    LINK_DOWN_STREAK = 0
    HISTORY = []
    ACTIVE_ACTIONS.clear()
    INCIDENTS.clear()
    ACTION_COOLDOWN.clear()
    try:
        open(EVENTS_FILE, "w").close()
    except Exception:
        pass
    try:
        os.remove(RUNTIME_FILE)
    except OSError:
        pass
    save_approvals({"approvals": []})
    write_json(STATE_FILE, clean_state())
    if os.path.exists(RESET_FLAG):
        os.remove(RESET_FLAG)
    try:
        with open(os.path.join(BASE, ".reset.done"), "w") as f:
            f.write("ok")
    except Exception:
        pass
    print("[reset] state, event, approvals dan aksi dibersihkan", flush=True)


def main():
    global PREV_COUNTERS, HISTORY, LAST_METRICS, LAST_ROUTERS, LAST_LINKS
    if not acquire_instance_lock():
        return 1
    atexit.register(release_instance_lock)
    load_baselines()
    knowledge_load_incidents()
    reconcile_startup_actions()
    try:
        with open(os.path.join(BASE, "agent.pid"), "w") as f:
            f.write(str(os.getpid()))
    except Exception:
        pass
    cfg0 = load_config()
    print(f"agent AI aktif: siklus {cfg0['interval_s']} dtk", flush=True)
    print(f"state: {STATE_FILE}", flush=True)

    while True:
        if os.path.exists(RESET_FLAG):
            reset_runtime()
            time.sleep(INTERVAL)
            continue

        cfg = load_config()
        interval = max(1, int(cfg["interval_s"]))
        try:
            metrics = collect_metrics()
            routers = collect_routers()
            r1_route = routers.get("r1", {}).get("routes", {}).get("10.0.2.2")
            active_path = active_path_from_route(r1_route)
            links = build_link_status(routers, metrics, active_path, cfg)
        except Exception as exc:
            print(f"[{iso(time.time())}] ERROR pengukuran: {exc}", flush=True)
            time.sleep(interval)
            continue

        # PPS dari counter per siklus (satu exec per container, bukan 8x)
        now = time.time()
        try:
            snap = read_counter_snapshot()
        except Exception:
            snap = {}
        if PREV_COUNTERS is not None:
            dt = now - PREV_COUNTERS["ts"]
            if dt > 0:
                for key in ("r1_eth1", "r1_eth4", "r1_eth5", "r3_eth1"):
                    cur, prev = snap.get(key), PREV_COUNTERS.get(key)
                    if cur is not None and prev is not None and cur >= prev:
                        metrics["pps_" + key] = max(0.0, (cur - prev) / dt)
                cur_proto = snap.get("proto") or {}
                prev_proto = PREV_COUNTERS.get("proto") or {}
                for proto, key in (
                    ("icmp", "pps_r1_icmp"), ("tcp", "pps_r1_tcp"), ("udp", "pps_r1_udp"),
                ):
                    cur, prev = cur_proto.get(proto), prev_proto.get(proto)
                    if cur is not None and prev is not None and cur >= prev:
                        metrics[key] = max(0.0, (cur - prev) / dt)
        PREV_COUNTERS = dict(snap, ts=now)
        metrics["source_ips"] = flood_source_ips(metrics, cfg)

        # Deteksi + penanganan + verifikasi semua insiden sekaligus;
        # masalah baru yang muncul di tengah langsung ikut ditangani.
        handle_cycle(metrics, routers, active_path, cfg)

        HISTORY.append({
            "ts": round(now, 3),
            "latency_ms": metrics.get("e2e_latency_ms")
            if metrics.get("e2e_latency_ms") is not None
            else metrics.get("link_latency_ms"),
            "pps": round(metrics.get("pps_r3_eth1") or 0, 2),
        })
        del HISTORY[:-60]

        LAST_METRICS = metrics
        LAST_ROUTERS = routers
        LAST_LINKS = links
        write_state(metrics, routers, links)
        time.sleep(interval)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nagent dihentikan.", flush=True)