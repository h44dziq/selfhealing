#!/usr/bin/env bash
# Hybrid Self-Healing Network - baseline FRR/OSPF/BFD
# Jalankan SETELAH: clab deploy --topo topologi.clab.yml
set -euo pipefail

PROJECT="shn"
P="clab-${PROJECT}"
R1="${P}-r1"
R2="${P}-r2"
R3="${P}-r3"
PC1="${P}-pc1"
PC2="${P}-pc2"
PC3="${P}-pc3"
PC4="${P}-pc4"

log() { printf '\n=== %s ===\n' "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

command -v docker >/dev/null 2>&1 || die "docker tidak ditemukan di PATH."

for c in "$R1" "$R2" "$R3" "$PC1" "$PC2" "$PC3" "$PC4"; do
  docker inspect "$c" >/dev/null 2>&1 \
    || die "Kontainer $c tidak ditemukan. Jalankan dulu: clab deploy --topo topologi.clab.yml"
done

log "Cek FRR"
for c in "$R1" "$R2" "$R3"; do
  docker exec "$c" vtysh -c 'show version' >/dev/null 2>&1 \
    || die "FRR tidak merespons di $c. Cek: docker exec -it $c ps aux"
done

log "Menunggu zebra/ospfd siap (startup race containerlab)"
for c in "$R1" "$R2" "$R3"; do
  for _ in $(seq 1 40); do
    if docker exec "$c" ps aux 2>/dev/null | grep -q '[z]ebra' \
       && docker exec "$c" vtysh -c 'show ip route' >/dev/null 2>&1; then
      break
    fi
    sleep 1
  done
done

TMPD="$(mktemp -d)"
trap 'rm -rf "$TMPD"' EXIT

set_ip() {
  local c="$1" dev="$2" cidr="$3"
  docker exec "$c" ip addr flush dev "$dev" scope global >/dev/null 2>&1 || true
  docker exec "$c" ip addr add "$cidr" dev "$dev"
  docker exec "$c" ip link set dev "$dev" up
}

log "IP statis sesuai rencana"
set_ip "$R1" eth1 10.0.1.1/24
set_ip "$R1" eth2 10.0.13.1/30
set_ip "$R1" eth3 10.0.12.1/30
set_ip "$R1" eth4 10.0.4.1/24
set_ip "$R1" eth5 10.0.5.1/24
set_ip "$R2" eth1 10.0.12.2/30
set_ip "$R2" eth2 10.0.23.2/30
set_ip "$R3" eth1 10.0.2.1/24
set_ip "$R3" eth2 10.0.13.2/30
set_ip "$R3" eth3 10.0.23.1/30
set_ip "$PC1" eth1 10.0.1.2/24
set_ip "$PC2" eth1 10.0.2.2/24
set_ip "$PC3" eth1 10.0.4.2/24
set_ip "$PC4" eth1 10.0.5.2/24

docker exec "$PC1" sh -c 'ip route del default 2>/dev/null || true; ip route add default via 10.0.1.1'
docker exec "$PC2" sh -c 'ip route del default 2>/dev/null || true; ip route add default via 10.0.2.1'
docker exec "$PC3" sh -c 'ip route del default 2>/dev/null || true; ip route add default via 10.0.4.1'
docker exec "$PC4" sh -c 'ip route del default 2>/dev/null || true; ip route add default via 10.0.5.1'

log "Menulis konfigurasi FRR"
cat >"$TMPD/r1.conf" <<'EOF'
hostname r1
!
interface eth1
 description pc1
 ip address 10.0.1.1/24
 ip ospf network point-to-point
 ip ospf passive
 no shutdown
!
interface eth2
 description r1-r3-utama
 ip address 10.0.13.1/30
 ip ospf network point-to-point
 ip ospf cost 1
 ip ospf bfd
 ip ospf hello-interval 1
 ip ospf dead-interval 4
 no shutdown
!
interface eth3
 description r1-r2-cadangan
 ip address 10.0.12.1/30
 ip ospf network point-to-point
 ip ospf cost 10
 ip ospf bfd
 ip ospf hello-interval 1
 ip ospf dead-interval 4
 no shutdown
!
interface eth4
 description pc3
 ip address 10.0.4.1/24
 ip ospf network point-to-point
 ip ospf passive
 no shutdown
!
interface eth5
 description pc4
 ip address 10.0.5.1/24
 ip ospf network point-to-point
 ip ospf passive
 no shutdown
!
router ospf
 router-id 1.1.1.1
 network 10.0.1.0/24 area 0
 network 10.0.4.0/24 area 0
 network 10.0.5.0/24 area 0
 network 10.0.13.0/30 area 0
 network 10.0.12.0/30 area 0
!
EOF

cat >"$TMPD/r2.conf" <<'EOF'
hostname r2
!
interface eth1
 description r2-r1
 ip address 10.0.12.2/30
 ip ospf network point-to-point
 ip ospf cost 10
 ip ospf bfd
 ip ospf hello-interval 1
 ip ospf dead-interval 4
 no shutdown
!
interface eth2
 description r2-r3
 ip address 10.0.23.2/30
 ip ospf network point-to-point
 ip ospf cost 10
 ip ospf bfd
 ip ospf hello-interval 1
 ip ospf dead-interval 4
 no shutdown
!
router ospf
 router-id 2.2.2.2
 network 10.0.12.0/30 area 0
 network 10.0.23.0/30 area 0
!
EOF

cat >"$TMPD/r3.conf" <<'EOF'
hostname r3
!
interface eth1
 description pc2
 ip address 10.0.2.1/24
 ip ospf network point-to-point
 ip ospf passive
 no shutdown
!
interface eth2
 description r3-r1-utama
 ip address 10.0.13.2/30
 ip ospf network point-to-point
 ip ospf cost 1
 ip ospf bfd
 ip ospf hello-interval 1
 ip ospf dead-interval 4
 no shutdown
!
interface eth3
 description r3-r2-cadangan
 ip address 10.0.23.1/30
 ip ospf network point-to-point
 ip ospf cost 10
 ip ospf bfd
 ip ospf hello-interval 1
 ip ospf dead-interval 4
 no shutdown
!
router ospf
 router-id 3.3.3.3
 network 10.0.2.0/24 area 0
 network 10.0.13.0/30 area 0
 network 10.0.23.0/30 area 0
!
EOF

apply_cfg() {
  local c="$1" f="$2"
  docker exec "$c" vtysh -c 'configure terminal' -c 'no router ospf' -c 'end' >/dev/null 2>&1 || true
  docker cp "$f" "$c:/tmp/frr.conf" >/dev/null
  if ! docker exec "$c" vtysh -f /tmp/frr.conf; then
    die "Gagal menerapkan konfigurasi FRR di $c"
  fi
  docker exec "$c" vtysh -c 'write memory' >/dev/null
}

apply_cfg "$R1" "$TMPD/r1.conf"
apply_cfg "$R2" "$TMPD/r2.conf"
apply_cfg "$R3" "$TMPD/r3.conf"
sleep 5

log "Menunggu OSPF/BFD stabil"
sleep 10

log "OSPF neighbor r1"
docker exec "$R1" vtysh -c 'show ip ospf neighbor'

log "BFD peers r1"
docker exec "$R1" vtysh -c 'show bfd peers'

log "Route r1 ke pc2"
docker exec "$R1" vtysh -c 'show ip route 10.0.2.2'

log "Ping pc1 -> pc2"
docker exec "$PC1" ping -c 3 -W 2 10.0.2.2