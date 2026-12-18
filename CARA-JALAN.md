# Cara Menjalankan hybrid-shn di Laptop Lain

Paket ini berisi lab **self-healing network**: 3 router FRR (r1, r2, r3) + 4 host
Alpine (pc1–pc4) di Containerlab, dengan agent Python (`agent.py`) yang memantau
jaringan tiap 2 detik, mendeteksi gangguan dari gejala, dan memperbaikinya sendiri
— termasuk beberapa gangguan sekaligus. Penjelasan konsep dan tabel kasus ada di
`README.md`; file ini fokus ke langkah menjalankannya dari nol di laptop lain.

## 1. Syarat laptop

- **Linux** (Ubuntu/Debian paling gampang). Di Windows, pakai **WSL2** dengan
  distro Ubuntu — semua perintah di bawah dijalankan di dalam WSL2.
- **Docker** terpasang dan berjalan.
- **Containerlab** terpasang.
- **Python 3** (3.10+). Agent hanya memakai library bawaan, tidak perlu
  `pip install` apa pun.
- **Internet** saat pertama kali jalan, untuk menarik image `alpine:3.20` dan
  `frrouting/frr:latest` (total beberapa ratus MB). Setelah itu bisa offline.
- RAM bebas ±2 GB cukup; lab-nya 7 container ringan.

Pasang Docker dan Containerlab di Ubuntu/WSL2:

```bash
# Docker
curl -fsSL https://get.docker.com | sh
sudo usermod -aG docker $USER   # lalu logout/login lagi (di WSL2: tutup & buka terminal)

# Containerlab
bash -c "$(curl -sL https://get.containerlab.dev)"

# Cek keduanya
docker ps
clab version
python3 --version
```

Di WSL2, Docker bisa juga lewat Docker Desktop dengan integrasi WSL2 diaktifkan;
yang penting perintah `docker ps` berhasil dari dalam distro Ubuntu.

## 2. Extract dan masuk folder

```bash
unzip hybrid-shn.zip
cd hybrid-shn
chmod +x *.sh
```

## 3. Nyalakan lab

```bash
./start.sh
```

Script ini menghancurkan lab lama (kalau ada), men-deploy topologi
(`topologi.clab.yml`), mengkonfigurasi IP + OSPF/BFD di semua router, lalu
menjalankan cek kesehatan. Tunggu sampai hasil ceknya **SEMUA OK** — artinya
tiap router punya tepat 2 neighbor OSPF Full dan 2 BFD up, dan pc1/pc3/pc4 bisa
ping server ujian pc2 (10.0.2.2).

Kalau lab sudah jalan dan hanya mau cek ulang: `./cek.sh`.

## 4. Jalankan agent dan dashboard

Buka **tiga terminal** di folder `hybrid-shn`:

```bash
# Terminal A — agent self-healing (biarkan jalan terus)
python3 agent.py

# Terminal B — dashboard web, lalu buka http://localhost:8501
python3 dashboard.py
# alternatif tanpa browser:
python3 cli_monitor.py          # ikuti event baru
python3 cli_monitor.py --once   # ringkasan state + 20 event terakhir

# Terminal C — suntik gangguan (langkah 5)
```

Agent tidak butuh API key apa pun. Kalau variabel `GEMINI_API_KEY` diset (di shell
yang sama dengan `python3 agent.py`/`./watchdog.sh`, atau ditulis di file `.env`),
agent memanggil Gemini bersamaan untuk tiap insiden. Tanpa itu demo tetap jalan
penuh dengan aturan lokal (event `AI_UNAVAILABLE` itu normal, bukan error).

Di WSL2, `export GEMINI_API_KEY=...` harus dijalankan di terminal WSL yang sama;
variabel dari PowerShell tidak otomatis masuk ke WSL. Cek koneksi AI dengan
`python3 cek_ai.py` — script menampilkan pesan error asli dari Google.

## 5. Suntik gangguan

Kasus satu per satu (reset di antara kasus):

```bash
./case1.sh   # link utama down -> BFD/OSPF pindah jalur sendiri
./reset.sh
./case2.sh   # link lambat 500ms -> agent menaikkan OSPF cost, trafik pindah
./reset.sh
./case3.sh   # ping flood 1 IP -> agent rate-limit IP itu
./reset.sh
./case4.sh   # flood dari banyak alias IP -> rate-limit subnet + hapus alias
./reset.sh
./case5.sh   # delay+loss ambigu -> diputuskan sebagai link lambat
./reset.sh
./case6.sh   # timer OSPF mismatch -> minta approval, klik Terapkan di dashboard
./reset.sh
```

Catatan case6: ini satu-satunya kasus manual. Agent minta persetujuan di
dashboard; klik **Terapkan** dalam 15 detik. Lewat dari itu statusnya EXPIRED
dan aksi tidak dijalankan — itu perilaku yang memang dirancang.

Gangguan acak (agent tidak dikasih tahu apa yang datang):

```bash
python3 chaos.py --seed 10 --faults 2   # delay + alias flood, semua otomatis
python3 chaos.py --seed 8  --faults 2   # flood + link down, semua otomatis
python3 chaos.py --seed 42 --faults 3   # ada timer mismatch: siap klik ≤15 dtk
```

Penting soal `--faults 3` ke atas: 7 jenis gangguan hanya terbagi 3 kelompok
yang tidak konflik fisik, jadi run 3 gangguan **selalu** ikut menyuntik
`timer_mismatch` yang butuh klik Terapkan. Run yang 100% otomatis pakai
`--faults 2`. Di akhir, chaos mencetak laporan: gangguan yang disuntik, status
akhir, insiden tercatat, dan mana yang sembuh.

Gangguan juga boleh ditumpuk tanpa reset di antaranya, misalnya `./case2.sh`
lalu `./case3.sh` — agent menangani semua insiden aktif secara paralel.

## 6. Reset dan mematikan lab

```bash
./reset.sh                    # bersihkan semua gangguan + state agent, lalu cek
clab destroy -t topologi.clab.yml   # matikan & hapus semua container lab
```

`reset.sh` aman dijalankan kapan pun, termasuk saat agent sedang jalan.
Untuk mulai bersih total (termasuk menghapus ingatan belajar agent di
`knowledge.db`), hapus file runtime-nya saat agent mati:

```bash
rm -f knowledge.db agent_state.json agent_events.jsonl agent_runtime.json approvals.json
```

## 7. Kalau ada masalah

- **`docker ps` permission denied** — user belum masuk grup docker, atau belum
  login ulang setelah `usermod`. Di WSL2, tutup semua terminal WSL lalu buka lagi.
- **`clab: command not found`** — Containerlab belum terpasang atau PATH belum
  segar; buka terminal baru, cek `clab version`.
- **Deploy gagal menarik image** — cek koneksi internet; tarik manual sekali:
  `docker pull alpine:3.20 && docker pull frrouting/frr:latest`.
- **`./cek.sh` tidak SEMUA OK** — jalankan `./start.sh` ulang (deploy dari nol).
  Kalau tetap gagal, lihat log container: `docker logs clab-shn-r1`.
- **Dashboard tidak terbuka** — pastikan `python3 dashboard.py` masih jalan di
  terminal B dan port 8501 tidak dipakai program lain. Dashboard default hanya
  listen di `127.0.0.1`; untuk diakses dari perangkat lain di LAN jalankan
  `DASHBOARD_HOST=0.0.0.0 python3 dashboard.py`.
- **`agent lain sudah berjalan (pid ...)`** — sudah ada `agent.py` aktif (mungkin
  dari `./watchdog.sh`). Hentikan yang lama dulu; agent kedua memang menolak
  jalan supaya tidak ada dua agent yang saling menimpa state.
- **Agent diam saja saat gangguan disuntik** — pastikan `python3 agent.py`
  jalan di terminal A *sebelum* gangguan disuntik, dan lab sehat (`./cek.sh`
  SEMUA OK) sebelum mulai.
- **Case6 selalu EXPIRED** — itu karena klik Terapkan lewat dari 15 detik;
  buka dashboard dulu sebelum menjalankan `./case6.sh`.
- **AI selalu `AI_UNAVAILABLE` walau API key sudah diisi** — jalankan
  `python3 cek_ai.py`. Penyebab umum: model `gemini-2.0-flash` sudah dimatikan
  Google (pakai `gemini-3.8-flash` di `agent_config.json`), kunci di-set di
  PowerShell (tidak terbaca WSL), file `.env` belum dibuat di folder ini, atau
  agent lama belum di-restart setelah kunci diisi.

## Isi paket

| File | Fungsi |
|---|---|
| `topologi.clab.yml` | Topologi Containerlab (r1–r3, pc1–pc4) |
| `start.sh` | Nyalakan lab dari nol + cek kesehatan |
| `router-setup.sh` | Konfigurasi IP, OSPF, BFD |
| `cek.sh` | Cek kesehatan lab |
| `agent.py` | Agent self-healing (deteksi, diagnosis, aksi, verifikasi) |
| `agent_config.json` | Ambang deteksi/pemulihan, cooldown, TTL, daftar aksi otomatis vs approval, model Gemini |
| `cek_ai.py` | Tes koneksi Gemini tanpa menjalankan lab |
| `test_agent_*.py` | Tes simulasi logika agent tanpa lab (`python3 -m unittest test_agent_multi test_agent_intermediate test_agent_stage2`) |
| `dashboard.py` + `dashboard.html` | Dashboard web di localhost:8501 |
| `cli_monitor.py` | Monitor event dari terminal |
| `case1.sh` … `case6.sh` | Suntikan gangguan per kasus |
| `chaos.py` | Suntikan gangguan acak + laporan hasil |
| `reset.sh` | Bersihkan gangguan dan state |
| `watchdog.sh` | Penjaga agent (opsional) |
| `README.md` | Penjelasan konsep, kasus, dan perilaku agent |
