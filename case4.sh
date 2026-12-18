#!/usr/bin/env bash
# Case 4: banjir banyak sumber — alias IP 10.0.1.10-15 di pc1, flood tiap IP.
# Agent mendeteksi PPS tinggi dengan banyak sumber, memasang RATE_LIMIT_SUBNET
# 10.0.1.0/24 + mencatat aksi cabut alias. Hanya menyuntik gangguan + event.
set -uo pipefail
cd "$(dirname "$0")"

P="clab-shn"
PC1="${P}-pc1"
LOG="case4_$(date +%Y%m%d_%H%M%S).log"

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
echo "===== CASE 4: banjir banyak sumber (alias IP 10.0.1.10-15) ====="
echo "Log: $LOG"

docker exec "$PC1" ip link set eth1 up 2>/dev/null || true
for ip in 10 11 12 13 14 15; do
  docker exec "$PC1" ip addr add "10.0.1.$ip/24" dev eth1 2>/dev/null || true
done

for ip in 10 11 12 13 14 15; do
  docker exec -d "$PC1" ping -I "10.0.1.$ip" -c 1000000 -i 0.02 -s 1400 10.0.2.2 >/dev/null 2>&1
done

inject_event "case4" "Banjir banyak sumber: alias 10.0.1.10-15 di pc1 mengirim ping flood ke 10.0.2.2; AI diharapkan RATE_LIMIT_SUBNET 10.0.1.0/24"
echo "Alias dan flood dimulai (6 sumber x ~50 pps)."
echo "Tunggu agent mendeteksi, pasang rate-limit subnet, dan cabut alias setelah normal."
echo "Bukti: python3 cli_monitor.py --once  atau buka dashboard http://localhost:8501"
echo "Log: $LOG"