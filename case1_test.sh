#!/usr/bin/env bash
# Case 1: jalur utama r1-r3 dimatikan, BFD+OSPF memindahkan trafik lewat r2.
# Jalankan dari folder project: ./case1_test.sh
set -euo pipefail

R1="clab-shn-r1"
R3="clab-shn-r3"
PC1="clab-shn-pc1"
TARGET="10.0.2.2"
LOG="$(pwd)/case1_$(date +%Y%m%d_%H%M%S).log"
MON=""

cleanup() {
  docker exec "$R1" ip link set eth2 up 2>/dev/null || true
  docker exec "$R3" ip link set eth2 up 2>/dev/null || true
  if [ -n "$MON" ]; then
    kill "$MON" 2>/dev/null || true
    wait "$MON" 2>/dev/null || true
  fi
}
trap cleanup EXIT

echo "[0] Baseline latency"
docker exec "$PC1" ping -c 5 -W 1 "$TARGET"

ROUTE=$(docker exec "$R1" vtysh -c 'show ip route 10.0.2.0/24')
echo
echo "[1] Baseline route r1"
echo "$ROUTE"
if ! printf '%s\n' "$ROUTE" | grep -q '10.0.13.2'; then
  echo "BATAL: r1 tidak lewat 10.0.13.2. Pastikan baseline benar dulu."
  exit 1
fi

docker exec "$R1" ip link set eth2 up
docker exec "$R3" ip link set eth2 up

echo
echo "[2] Memulai pemantauan 0.5 detik/probe. Log: $LOG"
(
  while true; do
    t=$(date +%s.%N)
    if out=$(docker exec "$PC1" ping -c 1 -W 1 "$TARGET" 2>&1); then
      rtt=$(printf '%s\n' "$out" | sed -n 's/.*time=\([0-9.]*\) ms.*/\1/p' | head -n1)
      echo "$t OK ${rtt:-NA}"
    else
      echo "$t LOSS -"
    fi
    sleep 0.5
  done
) >> "$LOG" &
MON=$!

sleep 3

echo
echo "[3] Menurunkan eth2 (r1-r3) di r1 dan r3"
T0=$(date +%s.%N)
docker exec "$R1" ip link set eth2 down
docker exec "$R3" ip link set eth2 down
sleep 2
echo "Route r1 saat gangguan:"
docker exec "$R1" vtysh -c 'show ip route 10.0.2.0/24'

echo
echo "[4] Menunggu 12 detik, lalu menghidupkan eth2 lagi"
sleep 12
docker exec "$R1" ip link set eth2 up
docker exec "$R3" ip link set eth2 up
sleep 8

kill "$MON" 2>/dev/null || true
wait "$MON" 2>/dev/null || true
MON=""

echo
echo "[5] Ringkasan Case 1"
awk -v t0="$T0" -v logfile="$LOG" '
  $1 + 0 >= t0 + 0 && $2 == "LOSS" && loss == "" { loss = $1 }
  $1 + 0 >= t0 + 0 && $2 == "OK" && loss != "" && rec == "" { rec = $1 }
  END {
    if (loss == "") {
      print "Tidak ada probe yang gagal: konvergensi lebih cepat dari interval 0.5s."
      print "Ini bukan kegagalan - lihat bagian [3] bahwa route pindah ke jalur cadangan."
      exit
    }
    if (rec == "") {
      print "Gangguan terdeteksi tapi tidak ada recovery dalam window."
      exit
    }
    n = 0; l = 0
    while ((getline line < logfile) > 0) {
      split(line, a, " ")
      if (a[1] + 0 >= loss + 0 && a[1] + 0 <= rec + 0) {
        n++
        if (a[2] == "LOSS") l++
      }
    }
    close(logfile)
    printf "waktu_probe_pertama_gagal=%.3f detik\n", loss - t0 + 0
    printf "waktu_pulih_antara_probe=%.3f detik\n", rec - loss + 0
    printf "total_downtime=%.3f detik\n", rec - t0 + 0
    printf "loss_samples=%d total_samples=%d\n", l, n
    printf "packet_loss=%.1f persen\n", (n > 0 ? 100 * l / n : 0)
  }
' "$LOG"

echo
echo "[6] Route setelah link kembali up"
docker exec "$R1" vtysh -c 'show ip route 10.0.2.0/24'

echo
echo "[7] Ping setelah pulih"
docker exec "$PC1" ping -c 3 -W 1 "$TARGET"

echo
echo "Log lengkap: $LOG"