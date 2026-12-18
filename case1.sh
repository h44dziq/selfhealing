#!/usr/bin/env bash
# Case 1: matikan jalur utama r1-r3, ukur failover ke r2, lalu pulihkan.
set -uo pipefail
cd "$(dirname "$0")"

P="clab-shn"
R1="${P}-r1"
R3="${P}-r3"
PC1="${P}-pc1"
LOG="case1_$(date +%Y%m%d_%H%M%S).log"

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
  docker exec "$R1" ip link set eth2 up 2>/dev/null || true
  docker exec "$R3" ip link set eth2 up 2>/dev/null || true
}
trap cleanup EXIT

route_r1() {
  docker exec "$R1" vtysh -c 'show ip route 10.0.2.0/24' 2>/dev/null | grep -E '^\s*\*' | head -n1
}

wait_route() {
  local pattern="$1"
  for _ in $(seq 1 40); do
    route_r1 | grep -qE "$pattern" && return 0
    sleep 0.5
  done
  return 1
}

echo "===== CASE 1: gangguan jalur utama r1-r3 ====="
echo "Log: $LOG"
echo
echo "[1] Baseline"
echo "  Route r1: $(route_r1)"
docker exec "$PC1" ping -c 3 -W 1 10.0.2.2 | tail -n2
echo
echo "[2] Menurunkan eth2 di r1 dan r3 (jalur utama mati)"
inject_event "case1" "Jalur utama r1-r3 (eth2) dimatikan; BFD/OSPF harus pindah ke r1-r2-r3 tanpa aksi agent"
docker exec "$R1" ip link set eth2 down
docker exec "$R3" ip link set eth2 down
sleep 1
if wait_route '10\.0\.12\.2.*via eth3'; then
  echo "  OK: r1 sudah memakai jalur cadangan"
else
  echo "  PERHATIAN: route belum pindah ke jalur cadangan"
fi
echo "  Route r1 saat gangguan: $(route_r1)"
echo
echo "[3] Mengukur ping selama 25 detik di jalur cadangan..."
docker exec "$PC1" ping -c 25 -i 1 -W 1 10.0.2.2 | tail -n2
echo
echo "[4] Menghidupkan eth2 lagi (jalur utama pulih)"
docker exec "$R1" ip link set eth2 up
docker exec "$R3" ip link set eth2 up
sleep 1
if wait_route '10\.0\.13\.2.*via eth2'; then
  echo "  OK: r1 kembali ke jalur utama"
else
  echo "  PERHATIAN: route belum kembali ke jalur utama"
fi
echo "  Route r1 akhir: $(route_r1)"
echo
echo "[5] Ping setelah pulih"
docker exec "$PC1" ping -c 3 -W 1 10.0.2.2 | tail -n2
echo
echo "[6] Menunggu agent verifikasi pulih (sekitar 20 detik)..."
sleep 20
echo "  Status agent: $(python3 -c "import json; print(json.load(open('agent_state.json')).get('status'))" 2>/dev/null)"
echo "  Insiden: $(python3 - <<'PY'
import json
try:
    s=json.load(open('agent_state.json'))
    i=(s.get('incidents') or [{}])[-1]
    print(f"{i.get('jenis')} / {i.get('aksi')} / {i.get('status')} / MTTR {i.get('mttr')} dtk")
except Exception:
    print('-')
PY
)"
echo
echo "Selesai. Bukti di terminal agent dan dashboard: LINK_DOWN -> VERIFIED_HEALED (MTTR)."
echo "Log: $LOG"