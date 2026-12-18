#!/usr/bin/env bash
# Case 3: banjir paket (DDoS) dari pc1 ke pc2.
# Agent mendeteksi lonjakan pps, memasang iptables hashlimit di r1 untuk
# ICMP dari 10.0.1.2, memverifikasi pps turun, lalu mencabut aturan saat normal.
set -uo pipefail
cd "$(dirname "$0")"

P="clab-shn"
PC1="${P}-pc1"
R1="${P}-r1"
R3="${P}-r3"
LOG="case3_$(date +%Y%m%d_%H%M%S).log"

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

cleanup() {
  docker exec "$PC1" pkill ping 2>/dev/null || true
  docker exec "$R1" iptables -D FORWARD \
    -s 10.0.1.2 -p icmp --icmp-type echo-request \
    -m hashlimit --hashlimit-name ddos-10-0-1-2-icmp --hashlimit-above 10/sec \
    --hashlimit-burst 20 --hashlimit-mode srcip -j DROP 2>/dev/null || true
}
trap cleanup EXIT

pps_counter() {
  docker exec "$1" cat /proc/net/dev 2>/dev/null | awk -v i="$2" '$1 == i":" {print $3; exit}'
}

pps1() {
  local a b
  a=$(pps_counter "${R1}" eth1)
  sleep 1
  b=$(pps_counter "${R1}" eth1)
  echo $(( ${b:-0} - ${a:-0} ))
}

pps3() {
  local a b
  a=$(pps_counter "${R3}" eth1)
  sleep 1
  b=$(pps_counter "${R3}" eth1)
  echo $(( ${b:-0} - ${a:-0} ))
}

rule_installed() {
  python3 - <<'PY' 2>/dev/null
import json
try:
    acts = json.load(open('agent_state.json')).get('active_actions') or []
except Exception:
    acts = []
print(str(any(a.get('action') == 'RATE_LIMIT_IP' for a in acts)).lower())
PY
}

route_r1() {
  docker exec "$R1" vtysh -c 'show ip route 10.0.2.0/24' 2>/dev/null | grep -E '^\s*\*' | head -n1
}

echo "===== CASE 3: banjir paket (DDoS) dari pc1 ke pc2 ====="
echo "Log: $LOG"
echo
echo "[1] Baseline"
echo "  Pps masuk dari pc1 (r1 eth1): $(pps1)/s"
echo "  Pps ke pc2 (r3 eth1): $(pps3)/s"
echo "  Route r1: $(route_r1)"
echo
echo "[2] Memulai banjir: 1500 ping besar (1400 byte) dari pc1 ke pc2"
inject_event "case3" "Banjir ICMP dari 10.0.1.2 ke 10.0.2.2; agent harus memasang RATE_LIMIT_IP dan memverifikasi pps turun"
docker exec -d "$PC1" ping -c 1500 -i 0.02 -s 1400 10.0.2.2 >/dev/null 2>&1
echo "  Flood dimulai (~50 pps selama sekitar 30 detik)"
echo
echo "[3] Menunggu agent mendeteksi dan memasang aturan rate-limit (maks 90 detik)..."
OK=0
for _ in $(seq 1 180); do
  if [ "$(rule_installed)" = "true" ]; then OK=1; break; fi
  sleep 0.5
done
if [ "$OK" = 1 ]; then
  echo "  OK: aturan iptables aktif di r1"
  sleep 4
  echo "  Rule counter:"
  docker exec "$R1" iptables -L FORWARD -n -v | grep '10.0.1.2' | sed 's/^/    /'
else
  echo "  PERHATIAN: aturan belum terpasang (pastikan agent.py jalan)"
fi
sleep 2
echo "  Pps masuk dari pc1: $(pps1)/s"
echo "  Pps ke pc2: $(pps3)/s"
echo "  Route r1: $(route_r1)"
echo
echo "[4] Menjaga flood sekitar 10 detik, lalu menghentikan pc1"
sleep 10
docker exec "$PC1" pkill ping 2>/dev/null || true
echo "  Flood dihentikan"
echo
echo "[5] Menunggu aturan dicabut saat trafik normal (maks 90 detik)..."
OK=0
for _ in $(seq 1 180); do
  if [ "$(rule_installed)" = "false" ]; then OK=1; break; fi
  sleep 0.5
done
if [ "$OK" = 1 ]; then
  echo "  OK: aturan rate-limit dicabut"
else
  echo "  PERHATIAN: aturan belum dicabut"
fi
sleep 2
echo "  Pps masuk dari pc1: $(pps1)/s"
echo "  Pps ke pc2: $(pps3)/s"
echo
echo "Selesai. Bukti di terminal agent dan dashboard: FLOOD_DETECTED ->"
echo "ACTION_APPLIED (RATE_LIMIT_IP) -> VERIFIED_HEALED -> ACTION_REMOVED."
echo "Log: $LOG"