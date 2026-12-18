# Self-Healing Network + AI Agent (lab hybrid-shn)

Demo jaringan sekolah dengan containerlab/FRR: pc1 (10.0.1.2), pc3 (10.0.4.2), pc4 (10.0.5.2) → r1 → r3 → pc2 server ujian (10.0.2.2), jalur cadangan r1–r2–r3. pc3/pc4 terhubung ke r1 lewat eth4/eth5 dengan subnet terpisah (10.0.4.0/24 dan 10.0.5.0/24) supaya trafik tiap komputer terukur terpisah. OSPF area 0 + BFD (hello 1/dead 4), cost utama 1 dan cadangan 10.

Agent `agent.py` mengukur setiap 2 detik, memutuskan, dan beraksi. Agent tidak
tahu masalah apa yang akan datang atau berapa banyak: setiap siklus ia memindai
semua gejala dan menangani **semua insiden yang terdeteksi secara paralel**
(insiden aktif disimpan per jenis di `active_incidents`, diverifikasi
masing-masing, masalah baru yang muncul di tengah penanganan langsung ditambah,
dan satu insiden manual/expired tidak memblokir insiden lain). Rule-based
langsung menjalankan aksi auto; Gemini dipanggil bersamaan (thread terpisah per
insiden) bila `GEMINI_API_KEY` diset. Tanpa kunci/API, demo tetap jalan dengan
fallback lokal dan event `AI_UNAVAILABLE`.

Karena agent hanya membaca gejala (bukan nomor case), gangguan boleh disuntik
satu, beberapa sekaligus, atau menyusul di tengah penanganan, misalnya
`./case2.sh` lalu `./case3.sh` tanpa reset di antaranya, atau `./case6.sh`
(timer, menunggu approval) disusul `./case3.sh` (flood tetap ditangani otomatis
selagi approval menunggu). Jalankan `./reset.sh` + `./cek.sh` sebelum rangkaian
tes berikutnya; `cek.sh` sekarang menuntut tepat 2 neighbor OSPF Full dan 2 BFD
up per router supaya jalur cadangan yang mati diam-diam ketahuan di awal.

## Menjalankan

```bash
# 1. jaringan + konfigurasi + cek kesehatan
./start.sh            # destroy/deploy topologi, router-setup.sh, cek.sh
# atau jika lab sudah jalan:
./cek.sh

# 2. terminal A: agent (selamat hidup)
python3 agent.py

# 3. terminal B: dashboard (http://localhost:8501) atau monitor terminal
python3 dashboard.py
python3 cli_monitor.py --once     # ringkas state + 20 event
python3 cli_monitor.py            # ikuti event baru

# 4. terminal C: suntik gangguan, lalu lihat dashboard/CLI
./case1.sh
./reset.sh
./case2.sh
./reset.sh
./case3.sh
./reset.sh
./case4.sh
./reset.sh
./case5.sh
./reset.sh
./case6.sh
```

`reset.sh` membersihkan: flood/ping di pc1/pc3/pc4, alias IP 10.0.X.10–20
(sesuai subnet tiap PC), qdisc netem di link utama dan cadangan, rule iptables
di r1, link, cost/timer OSPF, state/event/approval/aksi agent, lalu menampilkan
`cek.sh`.

Jika agent berjalan, `reset.sh` memakai flag `.reset` dan menunggu agent menulis
`.reset.done`; jika agent tidak berjalan, file runtime langsung dihapus.

## Kasus

| Kasus | Suntikan | Perilaku agent |
|---|---|---|
| 1 | eth2 r1/r3 down | BFD/OSPF pindah ke r1–r2–r3 tanpa aksi agent; saat link pulih trafik kembali ke utama. Incident `LINK_DOWN`, aksi `NONE`, MTTR dicatat. Script menahan gangguan 25 detik supaya agent sempat mendeteksi. |
| 2 | `tc netem delay 500ms` di r1 eth2 (link UP) | Agent detect latensi >100 ms → `RAISE_COST` (cost 100) → trafik ke r2; setelah delay dihapus dan link normal 15 siklus, cost dikembalikan ke 1. |
| 3 | ping flood dari 10.0.1.2 | `RATE_LIMIT_IP` hashlimit 10/s di r1; pps turun; setelah normal 15 siklus aturan dicabut. Banjir dari pc3/pc4 juga terdeteksi (ingress eth4/eth5); protokol ICMP/TCP/UDP dibaca dari `/proc/net/snmp` r1 dan template iptables dipilih sesuai protokol. |
| 4 | alias 10.0.1.10–15 + flood tiap IP di pc1 | `RATE_LIMIT_SUBNET 10.0.1.0/24` + aksi `REMOVE_ALIASES`; subnet mengikuti host terdeteksi (mis. pc4 → 10.0.5.0/24); flood masih aktif aksi tetap ada, dibersihkan saat flood berhenti/reset. |
| 5 | `tc netem delay 200ms loss 10%` di r1 eth2, PPS rendah | Ambiguitas diputuskan sebagai link lambat (bukan banjir) → `RAISE_COST`. |
| 6 | r1 eth3 hello 10/dead 40 vs r2 eth1 1/4 | Tanpa aturan lokal; agent minta persetujuan `SET_OSPF_TIMER` (manual). Klik **Terapkan** → timer dikembalikan, neighbor Full. Tanpa klik 15 dtk → `APPROVAL_EXPIRED`, aksi tidak dijalankan. Aksi dicatat dibatalkan setelah 15 siklus normal, tetapi timer tetap 1/4. |

Kasus 4–6 hanya menyuntikkan gangguan + event `CASE_INJECTED`; reset digunakan
antara kasus. Case 1–3 sudah memverifikasi/memulihkan di dalam script.

Selain kasus di atas, saat jalur utama sehat agent tetap memantau jalur
cadangan (r1–r2, r2–r3). Bila salah satunya melemah/loss, muncul insiden
`BACKUP_DEGRADED` (aksi `NONE`, hanya peringatan dini + eskalasi bila menetap).

## Konfigurasi (`agent_config.json`)

```json
{
  "interval_s": 2,
  "verify_cycles": 4,
  "max_attempts": 3,
  "approval_wait_s": 15,
  "restore_cycles": 15,
  "latency_threshold_ms": 100,
  "backup_latency_threshold_ms": 100,
  "pps_flood_threshold": 20,
  "hysteresis_pct": 20,
  "cooldown_cycles": 10,
  "action_ttl_cycles": 900,
  "auto": ["RAISE_COST", "RESTORE_COST", "RATE_LIMIT_IP", "RATE_LIMIT_SUBNET"],
  "manual": ["BLOCK_IP", "SET_OSPF_TIMER"],
  "gemini_model": "gemini-3.8-flash"
}
```

Semua ambang di atas dipakai agent (bukan konstanta mati): batas deteksi
lambat/banjir, ambang jalur cadangan, hysteresis pemulihan (`hysteresis_pct`:
pulih harus di bawah `latency_threshold_ms × (1 − hysteresis_pct/100)` agar
tidak bolak-balik di ambang), cooldown anti-flap (`cooldown_cycles` setelah
aksi dicabut), TTL aksi sementara (`action_ttl_cycles`), siklus normal sebelum
aksi dicabut, dan jumlah siklus verifikasi/percobaan maksimal.

## Persetujuan

Aksi manual masuk `approvals.json` dengan status `pending` dan kedaluwarsa
15 detik. Dashboard `POST /approve` atau tombol **Terapkan** mengubah ke
`approved`; agent mengeksekusi dan menuliskan `approved_by: dashboard`.
`/dismiss` membatalkan. Tanpa klik, agent memunculkan `APPROVAL_EXPIRED` dan
incident menjadi `EXPIRED`.

`agent.py` dan `dashboard.py` memakai file lock (`approvals.json.lock`) yang
sama sehingga approval tidak saling menimpa saat dibaca/ditulis bersamaan, dan
approval yang sudah disetujui selalu dicek ulang `expires_at`-nya sebelum
dieksekusi. Dashboard default hanya mendengarkan di `127.0.0.1:8501`
(set `DASHBOARD_HOST=0.0.0.0` bila perlu diakses dari LAN).

## AI (opsional)

Set `GEMINI_API_KEY` di lingkungan, atau tulis `GEMINI_API_KEY=...` di file `.env`
folder ini (sudah masuk `.gitignore`; agent memuatnya otomatis saat start). Jangan
commit kunci ke file project. Restart agent/watchdog setelah mengisi kunci.
Model default `gemini-3.8-flash` di `agent_config.json` (bisa diganti lewat env
`GEMINI_MODEL`; alternatif murah: `gemini-3.5-flash-lite`). Model lama
`gemini-2.0-flash` sudah dimatikan Google dan selalu gagal 404.

Cek koneksi AI tanpa menjalankan lab: `python3 cek_ai.py`. Pesan error asli dari
Google (mis. API key tidak valid, kuota habis, model tidak ada) juga muncul di
event `AI_UNAVAILABLE`.

Agent mengirim
konteks: latensi/loss, PPS, jalur, aksi rule, `show ip ospf neighbor`, `show bfd peers`
ringkas, error interface, IP sumber trafik r1, dan 20 event terakhir. LLM harus balas
JSON `{diagnosis, action, params, alasan, keyakinan}`; action di-whitelist dan
divalidasi (IP/subnet dari sumber trafik, interface ada, timer valid, cost 1–65535).
Agent tidak mengeksekusi teks AI sebagai shell. Saran AI setelah 4 siklus pulih
hanya laporan; bila belum pulih dan aksi AI auto, AI boleh mengeksekusi; manual menunggu approval.
Maks 3 percobaan lalu `CRITICAL` + `ESCALATED`; aksi yang memperburuk → `ROLLED_BACK`.

## State dan event

- `agent_state.json`: `status`, `latency_ms`, `pps`, `active_path`, `confidence`,
  `diagnosis`, `recommended_action`, `pending_approval`, `pending_approvals`,
  `active_incidents`, `active_incident_count`, `link_status`, `incidents`,
  `active_actions`, `knowledge` (termasuk `action_stats`), `history` (60 titik),
  `events` (40 event terakhir untuk log dashboard).
- `agent_events.jsonl`: `CASE_INJECTED`, `AI_CALLED`, `AI_DECISION`, `AI_ACTION`,
  `AI_UNAVAILABLE`, `VERIFIED_HEALED`, `VERIFY_FAILED`, `ESCALATED`, `ROLLED_BACK`,
  `APPROVAL_EXPIRED`, `ACTION_APPLIED`, `ACTION_REMOVED`, `ACTION_FAILED`,
  `ACTION_EXPIRED` (TTL), `ACTION_RECONCILED` (adopsi aksi lama setelah restart),
  `INCIDENT_CLOSED`, `BACKUP_DEGRADED_DETECTED`.
- `agent_runtime.json`: daftar aksi yang sedang terpasang; ditulis setiap aksi
  berubah dan direkonsiliasi saat agent start (aksi lama yang masih terpasang
  diadopsi lalu dicabut saat jaringan normal).
- `agent.lock`: lock single-instance; agent kedua (mis. `agent.py` manual saat
  `watchdog.sh` jalan) langsung keluar dengan pesan `agent lain sudah berjalan`.
- `approvals.json`: antrean approval dashboard (dengan file lock).
- `knowledge.db` (SQLite): histori metrik, insiden, baseline, dan statistik
  sukses/gagal per jenis-insiden–aksi (`action_stats`). Saat start, agent memuat
  histori insiden dan memakai statistik itu untuk memilih aksi auto dengan
  riwayat terbaik (aksi manual tidak pernah dipilih otomatis). ID insiden baru
  melanjutkan nomor terbesar sehingga tidak bentrok setelah restart.
- `agent_config.json`: lihat bagian Konfigurasi di atas.

Catatan: keputusan rule-based tidak disebut AI; bedakan `ACTION_APPLIED` (rule)
dari `AI_ACTION` (AI/disetujui dashboard).

## Arsitektur (MAPE-K)

Sistem ini mengikuti kerangka autonomic computing yang dipakai self-healing
network di industri, diskalakan ke lab Containerlab/FRR (emulasi: protokol
OSPF/BFD dan paketnya asli, yang buatan hanya kabel/kotaknya):

| Lapisan | Di sistem ini |
|---|---|
| Monitor | Polling metrik + status routing tiap 2 detik lewat lapisan transport (`docker exec` di lab; `SHN_TRANSPORT=ssh` + `SHN_SSH_HOSTS` untuk router fisik, otak tidak berubah). Probe dijalankan paralel dan counter dibaca sekali per container per siklus; termasuk probe jalur cadangan (r1–r2, r2–r3), ingress pc1/pc3/pc4, serta counter protokol ICMP/TCP/UDP r1 |
| Analyze | Baseline adaptif EWMA per metrik, deteksi anomali tak dikenal (`UNKNOWN_ANOMALY`, aksi aman lewat approval), korelasi gejala (anomali yang sudah dijelaskan insiden lain tidak diduplikat), prediksi tren latensi (aksi preventif sebelum ambang terlampaui), pemantauan jalur cadangan (`BACKUP_DEGRADED`), semua ambang dari config |
| Plan | Playbook aksi tervalidasi (template ICMP/UDP/TCP, subnet per host) + policy auto/manual di `agent_config.json` + pemilihan aksi auto dari riwayat `action_stats` di `knowledge.db` |
| Execute | Eksekusi transaksional (gagal di tengah → dikembalikan), verifikasi per insiden dengan hysteresis, rollback hanya aksi insiden itu, retry, eskalasi setelah batas percobaan, anti-flap cooldown, TTL aksi sementara, adopsi ulang aksi lama setelah restart |
| Knowledge | SQLite `knowledge.db`: histori metrik, insiden, baseline, statistik sukses/gagal aksi. Agent memuat histori saat start dan tidak mulai dari nol; ringkasannya tampil di state/dashboard |

Agent hanya tahu dari gejala: event `CASE_INJECTED` dari script tes tidak
dibaca agent (termasuk konteks AI), dan chaos injector terpisah total.

## Chaos test (pembuktian natural)

```bash
./start.sh                 # jaringan nyala + cek aman semua
./watchdog.sh              # terminal A: agent + watchdog (restart kalau mati)
python3 dashboard.py       # terminal B
python3 chaos.py --dry-run --seed 42 --faults 3   # lihat rencana
python3 chaos.py --seed 42 --faults 3             # suntik acak bertahap
```

Jenis, jumlah, urutan, dan timing gangguan dipilih acak (seed sama = rencana
sama, untuk pengulangan). Pilihan gangguan: `link_down`, `delay`,
`gradual_delay`, `loss_delay`, `flood` (pc1), `flood_pc3` (eth4 r1),
`alias_flood`, `delay_backup` (netem di r1–r2, memicu `BACKUP_DEGRADED`), dan
`timer_mismatch`. Gangguan yang konflik fisik (mis. delay di link mati) tidak
dipilih bersamaan. Semua gangguan dibersihkan otomatis di akhir,
lalu laporan dicetak: insiden tercatat, yang sembuh sendiri, MTTR, dan
ringkasan histori dari Knowledge. Tanpa `--seed`, acaknya sungguhan.

Catatan jujur: ini prototipe intermediate di lab emulasi. Yang belum ditiru
dari produksi: skala ribuan perangkat, streaming telemetry (gNMI/SNMP),
ML dari data historis panjang, simulasi dampak (digital twin) sebelum aksi,
dan controller redundan multi-node.
