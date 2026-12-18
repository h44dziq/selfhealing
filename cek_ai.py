#!/usr/bin/env python3
"""Diagnosa koneksi AI (Gemini) tanpa menjalankan lab.

Jalankan: python3 cek_ai.py
Membaca GEMINI_API_KEY dari environment atau file .env, lalu mengirim satu
permintaan kecil ke model di agent_config.json (atau env GEMINI_MODEL) dan
menampilkan hasil atau pesan error aslinya.
"""
import json
import os
import sys

import agent


def main():
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    model = agent.load_config().get("gemini_model")
    print(f"Model        : {model}")
    if key:
        masked = f"{key[:4]}...{key[-4:]}" if len(key) > 8 else "****"
        print(f"API key      : terdeteksi ({masked}, {len(key)} karakter)")
    else:
        print("API key      : TIDAK ADA.")
        print("               Set GEMINI_API_KEY di terminal (export GEMINI_API_KEY=...)")
        print("               atau tulis GEMINI_API_KEY=... di file .env pada folder ini,")
        print("               lalu restart agent.py.")
        return 1
    context = (
        "Insiden INC-0001 (SLOW_LINK)\n"
        "Penyebab lokal: latensi link r1-r3 500 ms > 100 ms\n"
        "Aksi rule-based: RAISE_COST\n"
        "Latensi link r1-r3: 500 ms (loss 0%)\n"
        "Latensi end-to-end pc1->pc2: 500 ms (loss 0%)\n"
        "PPS r1 eth1: 0/s\n"
        "PPS r3 eth1 (ke pc2): 0/s\n"
        "Jalur aktif: utama (r1-r3)\n"
        "Sumber IP teramati di pc1/r1: 10.0.1.2\n"
    )
    print("Menghubungi Gemini...")
    rec, err = agent.call_gemini(context, model)
    if rec is None:
        print(f"HASIL        : GAGAL -> {err}")
        return 1
    print("HASIL        : OK, AI merespons:")
    print(json.dumps(rec, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
