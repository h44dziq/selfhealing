#!/usr/bin/env bash
# Case 6: salah konfigurasi timer OSPF — r1 eth3 10/40 vs r2 eth1 1/4,
# adjacency putus padahal link menyala. Tanpa aturan lokal; AI/fallback harus
# menemukan ketidakcocokan dan meminta SET_OSPF_TIMER (manual approval).
# Hanya menyuntik konfigurasi + event.
set -uo pipefail
cd "$(dirname "$0")"

P="clab-shn"
R1="${P}-r1"
R2="${P}-r2"
LOG="case6_$(date +%Y%m%d_%H%M%S).log"

inject_event() {
  local case_name="$1" message="$2"
  python3 - "$case_name" "$message" >> agent_events.jsonl <<'PY'
import json, sys, time
print(json.dumps({
    "ts": time.time(),
    "time": time.strftime("%Y-%m-%d %H:%M:%S"),
    "event": "CASE_INJECTED",
    "case": sys.argv[1],
    "message": sys.argv[2],
    "severity": "warning",
}, ensure_ascii=False))
PY
}

exec > >(tee -a "$LOG") 2>&1
echo "===== CASE 6: timer OSPF tidak cocok (r1 eth3 10/40 vs r2 eth1 1/4) ====="
echo "Log: $LOG"

# pastikan r2 eth1 normal, lalu buat ketidakcocokan di r1 eth3
docker exec "$R2" vtysh -c 'configure terminal' -c 'interface eth1' \
  -c 'ip ospf hello-interval 1' -c 'ip ospf dead-interval 4' -c 'end' >/dev/null 2>&1 || true

docker exec "$R1" vtysh -c 'configure terminal' -c 'interface eth3' \
  -c 'ip ospf hello-interval 10' -c 'ip ospf dead-interval 40' -c 'end' >/dev/null 2>&1

sleep 3
inject_event "case6" "Timer r1 eth3 10/40 vs r2 eth1 1/4; adjacency putus padahal link menyala. AI harus menemukan ketidakcocokan -> SET_OSPF_TIMER (manual)"
echo "Timer dimalat di r1 eth3; r2 eth1 tetap 1/4."
echo "Agent harus menyatakan MENUNGGU_APPROVAL dan dashboard menampilkan Tombol Terapkan."
echo "Tanpa klik 15 dtk -> APPROVAL_EXPIRED dan aksi tidak dijalankan."
echo "Log: $LOG"