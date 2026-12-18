#!/usr/bin/env python3
"""Chaos injector: suntik gangguan acak, agent tidak diberi tahu apa-apa.

Meniru chaos engineering di industri: jenis gangguan, jumlah, urutan, dan
timing dipilih acak (bisa diulang persis dengan --seed). Injector terpisah
total dari agent: ia tidak menulis event yang dibaca agent, hanya lognya
sendiri (chaos_log.json) untuk laporan akhir.

Contoh:
  python3 chaos.py --dry-run                 # lihat rencana tanpa menyuntik
  python3 chaos.py --seed 42 --faults 3      # 3 gangguan acak bertahap
  python3 chaos.py --seed 7 --faults 2 --duration 90

Semua gangguan selalu dibersihkan di akhir (termasuk saat Ctrl+C), lalu
laporan dibaca dari agent_state.json + agent_events.jsonl: berapa insiden,
berapa sembuh sendiri, MTTR-nya.
"""
import argparse
import json
import os
import random
import subprocess
import sys
import time

BASE = os.path.dirname(os.path.abspath(__file__))
P = "clab-shn"

FAULTS = [
    "link_down",       # eth2 r1/r3 mati
    "delay",           # netem delay 500ms di r1 eth2
    "gradual_delay",   # delay naik bertahap (uji prediksi tren)
    "loss_delay",      # delay 200ms + loss 10%
    "flood",           # ping flood satu sumber (pc1)
    "flood_pc3",       # ping flood dari pc3 lewat eth4 r1
    "alias_flood",     # flood banyak IP alias
    "delay_backup",    # jalur cadangan r1-r2 melambat (BACKUP_DEGRADED)
    "timer_mismatch",  # timer OSPF r1 eth3 10/40 (manual approval)
]

# Gangguan yang saling menutupi/konflik secara fisik tidak dipilih bersamaan:
# delay di link yang mati tidak terukur, dua netem di interface sama bertabrakan.
CONFLICTS = {
    "link_down": {"delay", "gradual_delay", "loss_delay"},
    "delay": {"link_down", "gradual_delay", "loss_delay"},
    "gradual_delay": {"link_down", "delay", "loss_delay", "delay_backup"},
    "loss_delay": {"link_down", "delay", "gradual_delay"},
    "flood": {"alias_flood", "flood_pc3"},
    "flood_pc3": {"flood", "alias_flood"},
    "alias_flood": {"flood", "flood_pc3"},
    "delay_backup": {"gradual_delay"},
    "timer_mismatch": set(),
}


def plan(seed, faults):
    """Rencana gangguan deterministik dari seed, bebas konflik fisik."""
    rng = random.Random(seed)
    pool = FAULTS[:]
    rng.shuffle(pool)
    chosen = []
    for fault in pool:
        if len(chosen) >= faults:
            break
        if any(fault in CONFLICTS[c] for c in chosen):
            continue
        chosen.append(fault)
    return sorted(((fault, rng.randint(0, 15)) for fault in chosen),
                  key=lambda item: item[1])


def dexec(container, *args):
    return subprocess.run(
        ["docker", "exec", container, *args],
        capture_output=True, text=True, timeout=15,
    )


def dexec_detached(container, *args):
    return subprocess.run(
        ["docker", "exec", "-d", container, *args],
        capture_output=True, text=True, timeout=15,
    )


def vtysh(router, *commands):
    args = []
    for command in commands:
        args += ["-c", command]
    return dexec(f"{P}-{router}", "vtysh", *args)


def inject(fault):
    if fault == "link_down":
        dexec(f"{P}-r1", "ip", "link", "set", "eth2", "down")
        dexec(f"{P}-r3", "ip", "link", "set", "eth2", "down")
    elif fault == "delay":
        dexec(f"{P}-r1", "tc", "qdisc", "add", "dev", "eth2", "root",
              "netem", "delay", "500ms")
    elif fault == "loss_delay":
        dexec(f"{P}-r1", "tc", "qdisc", "add", "dev", "eth2", "root",
              "netem", "delay", "200ms", "loss", "10%")
    elif fault == "gradual_delay":
        # Naik 15ms tiap 2 detik sampai 150ms: agent yang prediktif harus
        # memindahkan trafik sebelum menembus ambang 100ms.
        dexec(f"{P}-r1", "tc", "qdisc", "add", "dev", "eth2", "root",
              "netem", "delay", "15ms")
        for delay in range(30, 151, 15):
            time.sleep(2)
            dexec(f"{P}-r1", "tc", "qdisc", "change", "dev", "eth2", "root",
                  "netem", "delay", f"{delay}ms")
    elif fault == "flood":
        dexec_detached(f"{P}-pc1", "ping", "-c", "100000", "-i", "0.02",
                       "-s", "1400", "10.0.2.2")
    elif fault == "flood_pc3":
        dexec_detached(f"{P}-pc3", "ping", "-c", "100000", "-i", "0.02",
                       "-s", "1400", "10.0.2.2")
    elif fault == "delay_backup":
        # Netem di link cadangan r1-r2: jalur utama tetap sehat, agent harus
        # memunculkan peringatan dini BACKUP_DEGRADED (aksi NONE).
        dexec(f"{P}-r1", "tc", "qdisc", "add", "dev", "eth3", "root",
              "netem", "delay", "500ms")
    elif fault == "alias_flood":
        for last in range(10, 16):
            dexec(f"{P}-pc1", "ip", "addr", "add", f"10.0.1.{last}/24",
                  "dev", "eth1")
            dexec_detached(f"{P}-pc1", "ping", "-I", f"10.0.1.{last}",
                           "-c", "100000", "-i", "0.02", "-s", "1400",
                           "10.0.2.2")
    elif fault == "timer_mismatch":
        vtysh("r1", "configure terminal", "interface eth3",
              "ip ospf hello-interval 10", "ip ospf dead-interval 40", "end")


def restore(fault):
    if fault == "link_down":
        dexec(f"{P}-r1", "ip", "link", "set", "eth2", "up")
        dexec(f"{P}-r3", "ip", "link", "set", "eth2", "up")
    elif fault in ("delay", "gradual_delay", "loss_delay"):
        dexec(f"{P}-r1", "tc", "qdisc", "del", "dev", "eth2", "root")
    elif fault == "flood_pc3":
        dexec(f"{P}-pc3", "pkill", "ping")
    elif fault == "delay_backup":
        dexec(f"{P}-r1", "tc", "qdisc", "del", "dev", "eth3", "root")
    elif fault in ("flood", "alias_flood"):
        dexec(f"{P}-pc1", "pkill", "ping")
        if fault == "alias_flood":
            for last in range(10, 16):
                dexec(f"{P}-pc1", "ip", "addr", "del", f"10.0.1.{last}/24",
                      "dev", "eth1")
    elif fault == "timer_mismatch":
        vtysh("r1", "configure terminal", "interface eth3",
              "ip ospf hello-interval 1", "ip ospf dead-interval 4", "end")


def report(injected):
    print("\n=== LAPORAN CHAOS ===")
    print(f"Gangguan disuntik : {', '.join(injected) or '-'}")
    try:
        with open(os.path.join(BASE, "agent_state.json")) as f:
            state = json.load(f)
    except Exception:
        print("agent_state.json tidak terbaca; agent jalan tidak?")
        return
    incidents = state.get("incidents") or []
    healed = [i for i in incidents if i.get("status") == "TERPULIH"]
    print(f"Status akhir      : {state.get('status')}")
    print(f"Insiden tercatat  : {len(incidents)}")
    print(f"Sembuh (TERPULIH) : {len(healed)}")
    mttrs = [i["mttr"] for i in healed if i.get("mttr") is not None]
    if mttrs:
        print(f"MTTR rata-rata    : {sum(mttrs) / len(mttrs):.1f} dtk")
    for inc in incidents:
        print(f"  {inc.get('id')} {inc.get('jenis')} -> {inc.get('status')}"
              f" (aksi {inc.get('aksi')}, MTTR {inc.get('mttr')})")
    knowledge = state.get("knowledge") or {}
    if knowledge.get("enabled"):
        print(f"Knowledge         : {knowledge.get('incidents_total')} insiden "
              f"sepanjang histori, {knowledge.get('incidents_healed')} sembuh, "
              f"MTTR historis {knowledge.get('avg_mttr_s')} dtk")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=None,
                        help="seed acak; kosong = acak sungguhan")
    parser.add_argument("--faults", type=int, default=3,
                        help="jumlah gangguan (default 3)")
    parser.add_argument("--duration", type=int, default=60,
                        help="detik gangguan dibiarkan sebelum dibersihkan")
    parser.add_argument("--dry-run", action="store_true",
                        help="tampilkan rencana saja, jangan menyuntik")
    args = parser.parse_args()

    seed = args.seed if args.seed is not None else random.randrange(1_000_000)
    schedule = plan(seed, max(1, args.faults))
    print(f"Seed {seed}, rencana: " +
          ", ".join(f"{fault} (+{delay} dtk)" for fault, delay in schedule))
    if args.dry_run:
        return 0

    injected = []
    started = time.time()
    try:
        for fault, delay in schedule:
            wait = started + delay - time.time()
            if wait > 0:
                time.sleep(wait)
            print(f"[{time.strftime('%H:%M:%S')}] suntik {fault}")
            inject(fault)
            injected.append(fault)
        print(f"Gangguan dibiarkan {args.duration} dtk, pantau dashboard...")
        time.sleep(args.duration)
    except KeyboardInterrupt:
        print("\nDihentikan, membersihkan gangguan...")
    finally:
        for fault in reversed(injected):
            restore(fault)
        with open(os.path.join(BASE, "chaos_log.json"), "w") as f:
            json.dump({"seed": seed, "injected": injected,
                       "finished_at": time.strftime("%Y-%m-%d %H:%M:%S")},
                      f, indent=2)
    print("Semua gangguan dibersihkan. Menunggu agent verifikasi pulih 20 dtk...")
    time.sleep(20)
    report(injected)
    return 0


if __name__ == "__main__":
    sys.exit(main())
