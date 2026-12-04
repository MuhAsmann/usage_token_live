# usage_token_live

Dashboard terminal untuk melihat **pemakaian token dan credit Claude Code secara live**.

Program membaca log lokal Claude Code (`~/.claude/projects/**/*.jsonl`), menjumlahkan token per request, lalu menghitung biaya dengan harga API per model. Tidak memakai library tambahan, tidak butuh API key, dan tidak mengirim data ke mana pun.

```
 Claude Code — pemakaian live   2026-12-04 14:56:10  ·  ● realtime (inotify)  ·  q = keluar
──────────────────────────────────────────────────────────────────────────────
               Request    Input   Output   CacheW   CacheR    Total      Biaya
 Hari ini          175      386   208.0K   852.0K    26.6M    27.7M     $16.30
 7 hari           1528     3.5K     1.3M     5.0M   208.6M   214.9M    $112.44
 10 mnt             16       34    53.7K   126.7K   952.8K     1.1M      $2.28
 Burn rate: 113.3K tok/mnt · $13.67/jam (rata-rata 10 menit terakhir)
──────────────────────────────────────────────────────────────────────────────
 Blok 5 jam aktif  14:00–19:00  █████░░░░░░░░░░░░░░░░░░░░░░░░░  sisa 4j 3m
   24 request · 2.2M token · $3.97  → proyeksi akhir blok ≈ $21.18
```

## Fitur

| Bagian | Isi |
|---|---|
| Ringkasan | Hari ini, 7 hari, dan 10 menit terakhir: jumlah request, token input/output/cache write/cache read, biaya |
| Burn rate | Token per menit dan USD per jam (rata-rata 10 menit terakhir) |
| Blok 5 jam | Rentang blok aktif, progress bar, sisa waktu, proyeksi biaya di akhir blok |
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
./claude_usage_live.py --once      # cetak sekali lalu keluar
./claude_usage_live.py --days 30   # baca log 30 hari terakhir (default 7)
./claude_usage_live.py --help      # daftar opsi
```

Tekan `q` atau `Ctrl+C` untuk keluar.

Tips: jalankan di panel terminal terpisah (tmux, split di terminal) di samping sesi Claude Code supaya pemakaian terlihat sambil bekerja.

### Opsi

| Opsi | Default | Keterangan |
|---|---|---|
| `-i`, `--interval` | `1` | Detik antar redraw jam/grafik; juga jeda scan bila inotify tidak tersedia |
| `--days` | `7` | Rentang log yang dibaca (hari) |
| `--once` | – | Cetak sekali lalu keluar (juga otomatis bila output bukan terminal) |
| `--no-inotify` | – | Matikan inotify, pakai polling biasa |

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

## Mengubah harga

Tabel harga ada di variabel `PRICES` di bagian atas `claude_usage_live.py` (USD per 1 juta token):

```python
#                      input  output  cw 5m  cw 1h  cache read
"claude-opus-5-5":    (4.00, 20.00,  5.00,  8.00, 0.20),
```

Model dicocokkan dengan prefix terpanjang. Model yang belum ada di tabel ditandai merah dan biayanya dihitung 0.

## Batasan

- Angka USD adalah **ekuivalen harga API**. Untuk pengguna langganan Pro/Max, angka ini estimasi nilai pemakaian, bukan tagihan.
- **Persentase sisa limit** langganan (seperti di `/usage`) tidak ditampilkan, karena datanya hanya ada di server Anthropic.
- Blok 5 jam dihitung sendiri dari log, bisa sedikit berbeda dengan hitungan resmi.
- Hanya pemakaian Claude Code di mesin ini yang terhitung; pemakaian claude.ai (web/app) tidak tercatat di log lokal.
