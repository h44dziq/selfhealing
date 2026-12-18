#!/usr/bin/env bash
# Reset kondisi lab + runtime agent: link up, bersihkan tc/iptables/alias,
# kembalikan cost/timer OSPF, bersihkan state/event/approval, lalu cek kesehatan.
set -uo pipefail
cd "$(dirname "$0")"

P="clab-shn"
R1="${P}-r1"; R2="${P}-r2"; R3="${P}-r3"; PC1="${P}-pc1"
PC3="${P}-pc3"; PC4="${P}-pc4"

echo "[reset] mematikan flood/ping di pc1/pc3/pc4..."
for pc in "$PC1" "$PC3" "$PC4"; do
  docker exec "$pc" pkill ping 2>/dev/null || true
  docker exec "$pc" pkill -f 'ping -I' 2>/dev/null || true
done

echo "[reset] menghapus alias IP 10.0.X.10-20 di pc1/pc3/pc4..."
for entry in "$PC1:10.0.1" "$PC3:10.0.4" "$PC4:10.0.5"; do
  pc="${entry%%:*}"; pref="${entry##*:}"
  for ip in $(seq 10 20); do
    docker exec "$pc" ip addr del "$pref.$ip/24" dev eth1 2>/dev/null || true
  done
done

echo "[reset] menghapus qdisc netem (utama + cadangan)..."
docker exec "$R1" tc qdisc del dev eth2 root 2>/dev/null || true
docker exec "$R3" tc qdisc del dev eth2 root 2>/dev/null || true
docker exec "$R1" tc qdisc del dev eth3 root 2>/dev/null || true
docker exec "$R2" tc qdisc del dev eth1 root 2>/dev/null || true
docker exec "$R2" tc qdisc del dev eth2 root 2>/dev/null || true
docker exec "$R3" tc qdisc del dev eth3 root 2>/dev/null || true

echo "[reset] membersihkan rule iptables FORWARD di r1..."
docker exec "$R1" iptables -F FORWARD 2>/dev/null || true

echo "[reset] memastikan link up..."
for r in r1 r2 r3; do
  ifaces="eth1 eth2 eth3"
  [ "$r" = "r1" ] && ifaces="eth1 eth2 eth3 eth4 eth5"
  for iface in $ifaces; do
    docker exec "${P}-${r}" ip link set "$iface" up 2>/dev/null || true
  done
done

echo "[reset] mengembalikan OSPF cost/timer..."
for r in r1 r3; do
  docker exec "${P}-${r}" vtysh -c 'configure terminal' -c 'interface eth2' \
    -c 'ip ospf cost 1' -c 'end' >/dev/null 2>&1 || true
done
docker exec "$R1" vtysh -c 'configure terminal' -c 'interface eth3' \
  -c 'ip ospf hello-interval 1' -c 'ip ospf dead-interval 4' -c 'end' >/dev/null 2>&1 || true
docker exec "$R2" vtysh -c 'configure terminal' -c 'interface eth1' \
  -c 'ip ospf hello-interval 1' -c 'ip ospf dead-interval 4' -c 'end' >/dev/null 2>&1 || true

echo "[reset] memicu reset runtime agent..."
touch .reset
rm -f .reset.done
for _ in $(seq 1 40); do
  [ -f .reset.done ] && break
  sleep 0.5
done

agent_running=0
if [ -f agent.pid ]; then
  pid=$(tr -dc '0-9' < agent.pid 2>/dev/null || true)
  if [ -n "${pid:-}" ] && kill -0 "$pid" 2>/dev/null; then agent_running=1; fi
fi
if [ "$agent_running" -eq 0 ] && pgrep -f 'python3 .*agent\.py' >/dev/null 2>&1; then
  agent_running=1
fi

if [ -f .reset.done ]; then
  rm -f .reset .reset.done
  echo "[reset] runtime agent sudah dibersihkan oleh agent"
elif [ "$agent_running" -eq 1 ]; then
  echo "[reset] PERHATIAN: agent belum memproses .reset; cek log agent"
  rm -f .reset
else
  echo "[reset] agent tidak berjalan; bersihkan file runtime langsung..."
  rm -f agent_state.json agent_events.jsonl agent_runtime.json agent.lock .reset .reset.done
  printf '{"approvals": []}\n' > approvals.json
fi

echo "[reset] hasil akhir:"
./cek.sh