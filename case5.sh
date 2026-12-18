#!/usr/bin/env bash
# Case 5: lambat ambigu — netem delay 200ms loss 10% di r1 eth2, PPS di bawah
# ambang banjir. Agent harus memutuskan link menurun (bukan banjir) dan
# menaikkan OSPF cost. Hanya menyuntik gangguan + event.
set -uo pipefail
cd "$(dirname "$0")"

P="clab-shn"
R1="${P}-r1"
LOG="case5_$(date +%Y%m%d_%H%M%S).log"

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
echo "===== CASE 5: lambat ambigu (delay 200ms + loss 10% di r1 eth2) ====="
echo "Log: $LOG"

docker exec "$R1" tc qdisc del dev eth2 root 2>/dev/null || true
docker exec "$R1" tc qdisc add dev eth2 root netem delay 200ms loss 10%

inject_event "case5" "Netem delay 200ms loss 10% di r1 eth2; trafik di bawah ambang PPS, AI harus memilih SLOW_LINK -> RAISE_COST"
echo "Delay/loss dimulai di r1 eth2 (link tetap UP)."
echo "Tunggu agent mendeteksi latensi >100ms, menaikkan cost, dan memverifikasi normal."
echo "Bukti: python3 cli_monitor.py --once  atau dashboard http://localhost:8501"
echo "Log: $LOG"