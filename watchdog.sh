#!/usr/bin/env bash
# Watchdog: yang menyembuhkan penyembuhnya. Kalau agent mati, nyalakan lagi.
# Pakai: ./watchdog.sh   (agent dijalankan dan diawasi dari sini)
set -uo pipefail
cd "$(dirname "$0")"

while true; do
  echo "[watchdog] menyalakan agent..."
  python3 agent.py
  echo "[watchdog] agent berhenti (exit $?), menyalakan ulang dalam 3 dtk. Ctrl+C untuk berhenti."
  sleep 3
done
