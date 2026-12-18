#!/usr/bin/env python3
"""Monitor terminal agent self-healing (Python standar).

python3 cli_monitor.py          # ikuti event baru (Ctrl-C berhenti)
python3 cli_monitor.py --once   # tampilkan state terakhir + 20 event terakhir
"""
import json
import os
import sys
import time

BASE = os.path.dirname(os.path.abspath(__file__))
EVENTS = os.path.join(BASE, "agent_events.jsonl")
STATE = os.path.join(BASE, "agent_state.json")


def load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return default


def load_events():
    out = []
    if not os.path.exists(EVENTS):
        return out
    try:
        with open(EVENTS) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    pass
    except OSError:
        pass
    return out


def hr(title=""):
    print("\n" + "=" * 78)
    if title:
        print(title)
        print("=" * 78)


def show_state():
    s = load_json(STATE, {})
    if not s:
        print("agent_state.json belum ada / kosong. Mulai agent: python3 agent.py")
        return

    hr("STATE SELF-HEALING")
    print(f"Status            : {s.get('status', '-')}")
    print(f"Latensi e2e       : {s.get('latency_ms')} ms")
    print(f"PPS ke pc2        : {s.get('pps')} /s")
    print(f"Jalur aktif       : {s.get('active_path', '-')}")
    print(f"Keyakinan         : {s.get('confidence')}")
    print(f"Diagnosis         : {s.get('diagnosis', '-')}")
    print(f"Aksi rekomendasi  : {s.get('recommended_action', 'NONE')}")
    print(f"Insiden aktif     : {s.get('active_incident_count', len(s.get('active_incidents') or []))}")

    for p in s.get("pending_approvals") or ([s["pending_approval"]] if s.get("pending_approval") else []):
        print(f"\nAPPROVAL MENUNGGU : {p.get('id')} — {p.get('action')} {p.get('params')}")
        print(f"  kedaluwarsa     : {p.get('expires_at')} (epoch)")

    print("\nLINK")
    links = s.get("link_status") or {}
    if not links:
        print("  (belum ada data)")
    for name, v in links.items():
        print(f"  {name:<12} {str(v.get('status')):<12} lat={v.get('latency_ms')} ms cost={v.get('cost')}")

    print("\nINSIDEN")
    incidents = s.get("incidents") or []
    if not incidents:
        print("  (belum ada insiden)")
    for inc in incidents[-10:]:
        print(f"  {inc.get('id')} | {inc.get('waktu')} | {inc.get('jenis')} | {inc.get('status')} | "
              f"aksi={inc.get('aksi')} | approved_by={inc.get('approved_by') or '-'} | mttr={inc.get('mttr')}")
        print(f"      penyebab: {inc.get('penyebab')}")

    print("\nAKSI AKTIF")
    actions = s.get("active_actions") or []
    if not actions:
        print("  (tidak ada)")
    for a in actions:
        print(f"  {a.get('action')} {a.get('params')} persistent={a.get('persistent')}")
        print(f"      undo: {a.get('undo')}")

    h = s.get("history") or []
    print(f"\nHISTORY: {len(h)} titik (60 terakhir)")
    for p in h[-5:]:
        print(f"  {time.strftime('%H:%M:%S', time.localtime(p.get('ts', 0)))} "
              f"lat={p.get('latency_ms')} ms pps={p.get('pps')}")


def show_events(limit=20):
    events = load_events()
    if not events:
        print("(belum ada event)")
        return
    print(f"\nEVENT (terakhir {min(limit, len(events))} dari {len(events)}):")
    for e in events[-limit:]:
        print(f"  {e.get('time')}  {e.get('event'):<20} {e.get('message')}")


def once():
    show_state()
    show_events(20)


def follow():
    print(f"Menunggu event di {EVENTS} ... Ctrl-C untuk berhenti.", flush=True)
    pos = os.path.getsize(EVENTS) if os.path.exists(EVENTS) else 0
    while True:
        try:
            if not os.path.exists(EVENTS):
                time.sleep(1)
                continue
            size = os.path.getsize(EVENTS)
            if size < pos:
                pos = 0
            with open(EVENTS, "r") as f:
                f.seek(pos)
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        e = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    print(f"{e.get('time')}  {e.get('event'):<20} {e.get('message')}", flush=True)
                    pos = f.tell()
        except OSError:
            pass
        time.sleep(1)


if __name__ == "__main__":
    if "--once" in sys.argv:
        once()
    else:
        try:
            follow()
        except KeyboardInterrupt:
            print("\nMonitor dihentikan.", flush=True)