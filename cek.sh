#!/usr/bin/env bash
# Cek kesehatan lab shn: container, FRR, OSPF, BFD, route, dan ping.
set -uo pipefail

P="clab-shn"
R1="${P}-r1"; R2="${P}-r2"; R3="${P}-r3"
PC1="${P}-pc1"; PC2="${P}-pc2"; PC3="${P}-pc3"; PC4="${P}-pc4"
FAIL=0

ok()  { printf '  [OK]   %s\n' "$1"; }
bad() { printf '  [FAIL] %s\n' "$1"; FAIL=1; }

echo "[1] Container"
for c in "$R1" "$R2" "$R3" "$PC1" "$PC2" "$PC3" "$PC4"; do
  if docker inspect "$c" >/dev/null 2>&1 && [ "$(docker inspect -f '{{.State.Running}}' "$c")" = "true" ]; then
    ok "kontainer $c running"
  else
    bad "kontainer $c tidak running"
  fi
done

echo "[2] FRR"
for c in "$R1" "$R2" "$R3"; do
  if docker exec "$c" vtysh -c 'show version' >/dev/null 2>&1; then
    ok "FRR respond $c"
  else
    bad "FRR tidak respond $c"
  fi
done

echo "[3] OSPF neighbor (harus tepat 2 Full per router: utama + cadangan)"
for c in "$R1" "$R2" "$R3"; do
  n=$(docker exec "$c" vtysh -c 'show ip ospf neighbor' 2>/dev/null | grep -c 'Full/' || true)
  if [ "${n:-0}" -eq 2 ]; then
    ok "$c: $n neighbor Full"
  else
    bad "$c: $n neighbor Full (harus 2, ada jalur yang mati diam-diam)"
  fi
done

echo "[4] BFD peer (harus tepat 2 up per router)"
for c in "$R1" "$R2" "$R3"; do
  n=$(docker exec "$c" vtysh -c 'show bfd peers' 2>/dev/null | grep -c 'Status: up' || true)
  if [ "${n:-0}" -eq 2 ]; then
    ok "$c: $n BFD up"
  else
    bad "$c: $n BFD up (harus 2)"
  fi
done

echo "[5] Route r1 -> 10.0.2.0/24 di jalur utama (10.0.13.2/eth2)"
if docker exec "$R1" vtysh -c 'show ip route 10.0.2.0/24' 2>/dev/null | grep -q '10.0.13.2.*via eth2'; then
  ok "r1 route via 10.0.13.2 eth2"
else
  bad "r1 route tidak di jalur utama"
  docker exec "$R1" vtysh -c 'show ip route 10.0.2.0/24' 2>/dev/null | sed 's/^/         /'
fi

echo "[6] Route r3 -> 10.0.1.0/24 lewat r1 (10.0.13.1/eth2)"
if docker exec "$R3" vtysh -c 'show ip route 10.0.1.0/24' 2>/dev/null | grep -q '10.0.13.1.*via eth2'; then
  ok "r3 route via 10.0.13.1 eth2"
else
  bad "r3 route tidak lewat r1"
  docker exec "$R3" vtysh -c 'show ip route 10.0.1.0/24' 2>/dev/null | sed 's/^/         /'
fi

echo "[7] Ping pc1/pc3/pc4 -> pc2"
for pc in "$PC1" "$PC3" "$PC4"; do
  if docker exec "$pc" ping -c 3 -W 1 10.0.2.2 2>&1 | grep -q '0% packet loss'; then
    ok "ping $(basename "$pc") -> pc2 0% loss"
  else
    bad "ping $(basename "$pc") -> pc2 ada loss"
    docker exec "$pc" ping -c 3 -W 1 10.0.2.2 2>&1 | sed 's/^/         /'
  fi
done

echo
if [ "$FAIL" -eq 0 ]; then
  echo "HASIL: SEMUA OK"
  exit 0
else
  echo "HASIL: ADA MASALAH"
  exit 1
fi