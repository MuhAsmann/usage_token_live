# usage_token_live

Dashboard terminal untuk melihat **pemakaian token dan credit Claude Code secara live**.

Program membaca log lokal Claude Code (`~/.claude/projects/**/*.jsonl`), menjumlahkan token per request, lalu menghitung biaya dengan harga API per model. Selain itu, program menampilkan **persentase limit akun** (sesi 5 jam & mingguan) yang sama dengan perintah `/usage`, berlaku gabungan untuk semua perangkat dan claude.ai. Tidak memakai library tambahan dan tidak butuh API key.

```
 Claude Code — pemakaian live   2026-12-04 14:56:10  ·  ● realtime (inotify)  ·  q = keluar
──────────────────────────────────────────────────────────────────────────────
 Limit akun (semua perangkat + claude.ai, sama dengan /usage)
   Sesi 5 jam      █████████████░░░░░░░░░░░░░░░░░  45.0% terpakai · sisa 55.0%  reset Sab 14:00 (2j 16m lagi)
   Mingguan        █████████░░░░░░░░░░░░░░░░░░░░░  31.6% terpakai · sisa 68.4%  reset Rab 05:00 (3h 17j lagi)
   Mingguan per sumber: Claude Code 32% · diperbarui 0 dtk lalu
──────────────────────────────────────────────────────────────────────────────
               Request    Input   Output   CacheW   CacheR    Total      Biaya
 Hari ini          175      386   208.0K   852.0K    26.6M    27.7M     $16.30
 7 hari           1528     3.5K     1.3M     5.0M   208.6M   214.9M    $112.44
 10 mnt             16       34    53.7K   126.7K   952.8K     1.1M      $2.28
 Burn rate: 113.3K tok/mnt · $13.67/jam (rata-rata 10 menit terakhir)
──────────────────────────────────────────────────────────────────────────────
 Blok 5 jam (log lokal)  14:00–19:00  █████░░░░░░░░░░░░░░░░░░░░░░░░░  sisa 4j 3m
   24 request · 2.2M token · $3.97  → proyeksi akhir blok ≈ $21.18
```

## Fitur

| Bagian | Isi |
|---|---|
| Limit akun | % terpakai & sisa untuk sesi 5 jam dan mingguan, waktu reset, rincian per sumber. Gabungan **semua perangkat + claude.ai**, sama dengan `/usage` |
| Ringkasan | Hari ini, 7 hari, dan 10 menit terakhir: jumlah request, token input/output/cache write/cache read, biaya |
| Burn rate | Token per menit dan USD per jam (rata-rata 10 menit terakhir) |
| Blok 5 jam (log lokal) | Perkiraan dari log komputer ini: rentang blok, progress bar, sisa waktu, proyeksi biaya di akhir blok |
| Sparkline | Biaya per menit selama 60 menit terakhir |
| Model & proyek | Pemakaian hari ini per model dan per proyek |
| Request terbaru | Daftar request terakhir; yang masuk dalam 5 detik terakhir disorot kuning |

**Realtime:** di Linux, program memantau folder log dengan inotify. Begitu Claude Code menulis baris baru, dashboard langsung digambar ulang (deteksi < 1 ms), tanpa menunggu jeda refresh. Di sistem tanpa inotify (mis. macOS), program otomatis memakai polling tiap `--interval` detik.

## Kebutuhan

- Linux atau macOS (memakai `termios`; Windows bisa lewat WSL)
- Python 3.8 atau lebih baru
- Claude Code sudah pernah dipakai di mesin ini, sehingga folder `~/.claude/projects` ada

## Instalasi

```bash
# 1. Clone repo
git clone git@github.com:MuhAsmann/usage_token_live.git
cd usage_token_live

# 2. Jadikan bisa dieksekusi
chmod +x claude_usage_live.py

# 3. (Opsional) Pasang sebagai perintah global `claude-usage`
mkdir -p ~/.local/bin
ln -sf "$PWD/claude_usage_live.py" ~/.local/bin/claude-usage
# pastikan ~/.local/bin ada di PATH, mis. tambahkan ke ~/.bashrc atau ~/.zshrc:
# export PATH="$HOME/.local/bin:$PATH"
```

## Penggunaan

```bash
./claude_usage_live.py             # mode live realtime
./claude_usage_live.py -i 5        # jam/grafik digambar ulang tiap 5 detik
./claude_usage_live.py --no-inotify  # paksa mode polling
./claude_usage_live.py --no-limit    # tanpa limit akun (tanpa akses jaringan)
./claude_usage_live.py --once      # cetak sekali lalu keluar
./claude_usage_live.py --days 30   # baca log 30 hari terakhir (default 7)
./claude_usage_live.py --help      # daftar opsi
```

Tombol: `q` / `Ctrl+C` keluar, `r` ambil ulang limit akun sekarang.

Tips: jalankan di panel terminal terpisah (tmux, split di terminal) di samping sesi Claude Code supaya pemakaian terlihat sambil bekerja.

### Opsi

| Opsi | Default | Keterangan |
|---|---|---|
| `-i`, `--interval` | `1` | Detik antar redraw jam/grafik; juga jeda scan bila inotify tidak tersedia |
| `--days` | `7` | Rentang log yang dibaca (hari) |
| `--once` | – | Cetak sekali lalu keluar (juga otomatis bila output bukan terminal) |
| `--no-inotify` | – | Matikan inotify, pakai polling biasa |
| `--no-limit` | – | Jangan ambil limit akun dari server; hanya log lokal, tanpa jaringan |
| `--limit-interval` | `60` | Detik antar pengambilan limit akun (minimum 30) |

### Lokasi log

Program mencari log di:

1. `$CLAUDE_CONFIG_DIR/projects` (bila variabel ini di-set; boleh beberapa path dipisah koma)
2. `~/.claude/projects`
3. `~/.config/claude/projects`

## Cara kerja

- Tiap respons model di log berisi `message.usage`: `input_tokens`, `output_tokens`, `cache_creation` (5 menit / 1 jam), `cache_read_input_tokens`.
- File dibaca **incremental**: hanya baris baru yang dibaca, jadi tetap ringan walau log besar.
- Di Linux, inotify (lewat `ctypes`, tanpa library tambahan) memberi tahu file mana yang berubah, termasuk folder sesi/subagent baru. Scan penuh tetap dijalankan tiap 30 detik sebagai jaring pengaman.
- Catatan: Claude Code menulis `usage` ke log saat sebuah respons selesai, jadi angka muncul per respons, bukan per token yang sedang di-stream.
- Satu respons bisa tercatat di beberapa baris log. Program menghitungnya sekali saja (dikenali dari `message.id` + `requestId`).
- Biaya = token × harga per juta token, dipisah per jenis (input, output, cache write 5m, cache write 1h, cache read). Mode `fast` dihitung 2×.
- Blok 5 jam dimulai pada jam bulat pesan pertama dan berganti setelah 5 jam atau setelah jeda 5 jam tanpa aktivitas.

## Limit akun

Persentase limit tidak ada di log lokal, jadi diambil dari server Anthropic (`https://api.anthropic.com/api/oauth/usage`), sumber yang sama dengan `/usage` di Claude Code. Karena limit dihitung per akun, angka ini sudah mencakup pemakaian di semua komputer dan claude.ai: cukup buka dashboard di satu komputer.

- **Tidak memakan token/kuota.** Ini hanya permintaan status, bukan memanggil model.
- **Autentikasi:** memakai token login Claude Code dari `~/.claude/.credentials.json` (atau `$CLAUDE_CONFIG_DIR/.credentials.json`). Token tidak ditampilkan, tidak disimpan ulang, dan tidak di-refresh oleh program ini; refresh tetap dilakukan Claude Code. Bila token kedaluwarsa, buka Claude Code sekali.
- **Frekuensi:** tiap 60 detik di thread terpisah (tekan `r` untuk ambil sekarang). Saat gagal, jeda dilipatgandakan sampai maks. 10 menit.
- **macOS:** Claude Code menyimpan token di Keychain, bukan di file, sehingga bagian ini menampilkan pesan "tidak ada". Bagian lain tetap berjalan.
- Endpoint ini tidak didokumentasikan resmi untuk pihak ketiga; bila Anthropic mengubahnya, bagian limit bisa berhenti bekerja tanpa mengganggu bagian lain. Pakai `--no-limit` untuk mematikannya.

## Mengubah harga

Tabel harga ada di variabel `PRICES` di bagian atas `claude_usage_live.py` (USD per 1 juta token):

```python
#                      input  output  cw 5m  cw 1h  cache read
"claude-opus-5-5":    (4.00, 20.00,  5.00,  8.00, 0.20),
```

Model dicocokkan dengan prefix terpanjang. Model yang belum ada di tabel ditandai merah dan biayanya dihitung 0.

## Batasan

- Angka USD adalah **ekuivalen harga API**. Untuk pengguna langganan Pro/Max, angka ini estimasi nilai pemakaian, bukan tagihan.
- Token, biaya, dan blok 5 jam lokal hanya dari log komputer ini. Yang mencakup semua perangkat hanya bagian **Limit akun**.
- Blok 5 jam lokal dihitung sendiri dari log; waktu reset resmi ada di bagian Limit akun.
- Hanya pemakaian Claude Code di mesin ini yang terhitung; pemakaian claude.ai (web/app) tidak tercatat di log lokal.
