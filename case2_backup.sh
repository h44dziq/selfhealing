#!/usr/bin/env bash
# Case 2: matikan jalur cadangan r1-r2, pastikan trafik tetap di jalur utama.
set -uo pipefail
cd "$(dirname "$0")"

P="clab-shn"
R1="${P}-r1"
R2="${P}-r2"
PC1="${P}-pc1"
LOG="case2_$(date +%Y%m%d_%H%M%S).log"

exec > >(tee -a "$LOG") 2>&1

cleanup() {
  docker exec "$R1" ip link set eth3 up 2>/dev/null || true
  docker exec "$R2" ip link set eth1 up 2>/dev/null || true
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

echo "===== CASE 2: gangguan jalur cadangan r1-r2 ====="
echo "Log: $LOG"
echo
echo "[1] Baseline"
echo "  Route r1: $(route_r1)"
docker exec "$PC1" ping -c 3 -W 1 10.0.2.2 | tail -n2
echo
echo "[2] Menurunkan link r1-r2 (eth3 di r1, eth1 di r2)"
docker exec "$R1" ip link set eth3 down
docker exec "$R2" ip link set eth1 down
sleep 5
echo "  Route r1 saat gangguan: $(route_r1)"
echo "  (harus tetap via 10.0.13.2/eth2, jalur utama)"
if wait_route '10\.0\.13\.2.*via eth2'; then
  echo "  OK: jalur utama masih dipakai"
else
  echo "  PERHATIAN: r1 ternyata tidak di jalur utama"
fi
echo
echo "[3] Mengirim ping 10 kali selama jalur cadangan mati"
docker exec "$PC1" ping -c 10 -i 1 -W 1 10.0.2.2 | tail -n2
echo
echo "[4] Menghidupkan kembali jalur cadangan"
docker exec "$R1" ip link set eth3 up
docker exec "$R2" ip link set eth1 up
sleep 5
echo "  Route r1 akhir: $(route_r1)"
echo
echo "[5] Ping setelah pulih"
docker exec "$PC1" ping -c 3 -W 1 10.0.2.2 | tail -n2
echo
echo "Selesai: jika route tetap utama dan ping 0% loss, jalur cadangan tidak diperlukan."
echo "Log: $LOG"