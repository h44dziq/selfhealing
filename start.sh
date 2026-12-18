#!/usr/bin/env bash
# Nyalakan lab dari nol: destroy -> deploy -> konfigurasi -> cek kesehatan.
set -uo pipefail
cd "$(dirname "$0")"

if command -v clab >/dev/null 2>&1; then
  CLAB="clab"
elif command -v containerlab >/dev/null 2>&1; then
  CLAB="containerlab"
else
  echo "ERROR: containerlab/clab tidak ditemukan." >&2
  exit 1
fi

echo "[1/3] Men-deploy topologi (lab lama akan dihancurkan)"
$CLAB destroy -t topologi.clab.yml >/dev/null 2>&1 || true
$CLAB deploy -t topologi.clab.yml

echo
echo "[2/3] Menkonfigurasi IP dan OSPF/BFD"
./router-setup.sh

echo
echo "[3/3] Mengecek kesehatan"
./cek.sh