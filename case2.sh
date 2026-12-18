#!/usr/bin/env bash
# Case 2: link r1-r3 tetap hidup tapi latensinya dinaikkan ke 500 ms.
# Decision engine menaikkan OSPF cost jalur utama; trafik pindah ke r2.
# Setelah delay dihapus, cost dikembalikan dan trafik balik ke jalur utama.
set -uo pipefail
cd "$(dirname "$0")"

P="clab-shn"
R1="${P}-r1"
R3="${P}-r3"
PC1="${P}-pc1"
LOG="case2_$(date +%Y%m%d_%H%M%S).log"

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
  docker exec "$R1" tc qdisc del dev eth2 root 2>/dev/null || true
}
trap cleanup EXIT

route_r1() {
  docker exec "$R1" vtysh -c 'show ip route 10.0.2.0/24' 2>/dev/null | grep -E '^\s*\*' | head -n1
}

latency_e2e() {
  docker exec "$PC1" ping -c 3 -i 0.5 -W 2 10.0.2.2 2>/dev/null | tail -n1
}

link_latency_ms() {
  docker exec "$R1" ping -c 1 -W 2 10.0.13.2 2>/dev/null \
    | sed -n 's/.*time=\([0-9.]*\) ms.*/\1/p' | head -n1
}

has_action() {
  python3 - "$1" <<'PY' 2>/dev/null
import json, sys
try:
    acts = json.load(open('agent_state.json')).get('active_actions') or []
except Exception:
    acts = []
print(str(any(a.get('action') == sys.argv[1] for a in acts)).lower())
PY
}

cost_value() {
  docker exec "$R1" vtysh -c 'show ip ospf interface eth2' 2>/dev/null \
    | sed -n 's/.*Cost: *\([0-9][0-9]*\).*/\1/p' | head -n1
}

echo "===== CASE 2: jalur r1-r3 lemot (500 ms) ====="
echo "Log: $LOG"
echo
echo "[1] Baseline"
echo "  Route r1: $(route_r1)"
echo "  Latensi end-to-end: $(latency_e2e)"
echo "  Latensi link r1-r3: $(link_latency_ms) ms"
echo
echo "[2] Menambahkan delay 500 ms di r1 eth2 (link tetap UP)"
inject_event "case2" "Netem delay 500ms di r1 eth2 (link UP); agent harus mendeteksi lambat dan menaikkan cost"
docker exec "$R1" tc qdisc add dev eth2 root netem delay 500ms
sleep 1
echo "  Latensi link r1-r3: $(link_latency_ms) ms"
echo
echo "[3] Menunggu decision engine menaikkan OSPF cost (maks 90 detik)..."
OK=0
for _ in $(seq 1 180); do
  if [ "$(has_action RAISE_COST)" = "true" ]; then OK=1; break; fi
  sleep 0.5
done
if [ "$OK" = 1 ]; then
  echo "  OK: cost jalur utama sekarang $(cost_value) (aksi RAISE_COST aktif)"
else
  echo "  PERHATIAN: cost belum berubah (pastikan agent.py jalan)"
fi
sleep 3
echo "  Route r1 saat ini: $(route_r1)"
echo "  Latensi end-to-end: $(latency_e2e)"
echo
echo "[4] Menghapus delay (link jadi normal lagi)"
docker exec "$R1" tc qdisc del dev eth2 root
OK=0
for _ in $(seq 1 180); do
  if [ "$(has_action RAISE_COST)" = "false" ]; then OK=1; break; fi
  sleep 0.5
done
if [ "$OK" = 1 ]; then
  echo "  OK: aksi RAISE_COST dicabut, cost jalur utama $(cost_value)"
else
  echo "  PERHATIAN: cost belum dikembalikan (agent masih memverifikasi)"
fi
sleep 3
echo "  Route r1 akhir: $(route_r1)"
echo "  Latensi end-to-end: $(latency_e2e)"
echo "  Latensi link r1-r3: $(link_latency_ms) ms"
echo
echo "Selesai. Bukti di terminal agent dan dashboard: SLOW_LINK_DETECTED ->"
echo "ACTION_APPLIED (RAISE_COST) -> VERIFIED_HEALED -> ACTION_REMOVED."
echo "Log: $LOG"