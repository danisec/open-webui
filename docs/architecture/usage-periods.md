# Usage token: periode harian, mingguan, bulanan

## Ringkasan

`Settings → Usage` mengandalkan tabel `chat_message`, yang **hanya mencatat
percakapan lewat UI chat**. Pemakaian lewat API key Open WebUI (OpenCode,
Cline, curl) tidak pernah menyentuh middleware chat, sehingga tidak tercatat
di mana pun.

Diukur pada 30 Okt 2026: satu request lewat `/api/chat/completions` dengan API
key mengembalikan `total_tokens: 3503`, dan **nol baris berubah di seluruh
tabel**. `last_used_at` pada `api_key` pun tetap `None`.

Karena itu ditambahkan tabel `api_usage` yang mencatat setiap panggilan model
yang selesai, dari kedua jalur masuk.

## Dua jalur, satu tabel

```
Browser (chat UI)
   └─ middleware ──> chat_message  (sudah ada, tidak diubah)
                  └─> api_usage    (backfill, source='chat')

OpenCode / API key
   └─ /api/chat/completions ──> api_usage  (source='api')  ← BARU
```

`api_usage` adalah satu-satunya tempat yang bisa menjawab "berapa token yang
dipakai akun ini", karena `chat_message` tidak pernah melihat jalur API key.

## Kenapa tabel baru, bukan `chat_message`

`chat_message.chat_id` adalah foreign key ke `chat`. Klien API tidak punya chat.
Memaksakan satu baris berarti membuat chat sekali-pakai — persis polusi yang
sudah dibereskan saat automation dipindah ke systemd timer.

## Cara `source` ditentukan

`utils/chat.py` memanggil `generate_chat_completion()` yang sama dengan jalur
API key. Tanpa pembeda, chat UI akan tercatat **dua kali**: sekali di
`chat_message`, sekali di `api_usage`.

Pembedanya ditanam di `get_current_user_by_api_key()`:

```python
request.state.auth_type = 'api_key'
```

`generate_chat_completion()` hanya mencatat bila penanda itu ada. Jadi:

| Pemanggil | `auth_type` | Dicatat di `api_usage` |
|---|---|---|
| Chat UI (via `utils/chat.py`) | tidak diset | tidak (sudah di `chat_message`) |
| API key | `'api_key'` | ya, `source='api'` |
| Task/automation internal | tidak diset | tidak |

## Streaming

Provider mengirim `usage` di chunk terakhir, dan hanya bila diminta. Untuk
streaming, respons dibungkus `_stream_and_record()`:

- chunk diteruskan **byte-identik** ke klien
- setiap baris `data:` dipindai untuk objek `usage`
- pencatatan terjadi di `finally`, jadi klien yang memutus koneksi tetap
  membukukan token yang sudah ditagih provider

## Backfill

Migrasi menyalin riwayat dari `chat_message` ke `api_usage` dengan
`source='chat'`. Tanpa ini panel akan tampak **kehilangan 126 juta token** saat
deploy, karena tabel baru mulai kosong sementara tiga tahun riwayat ada di
`chat_message`.

Baris dengan `usage` berisi teks `null` dilewati, karena tidak punya token dan
hanya akan menggelembungkan jumlah request.

Diverifikasi pada salinan DB produksi: **282 baris, 126.160.143 token** —
identik dengan baseline `chat_message`.

## Jebakan yang ditemukan saat membangun ini

### 1. Bentrok ID revisi Alembic

Revisi pertama memakai `a1b2c3d4e5f6`, yang **sudah dipakai** migrasi lain.
Akibatnya Alembic melaporkan:

```
CommandError: Cycle is detected in revisions (...)
```

dan container **gagal start sama sekali** — bukan gagal migrasi, tapi gagal
boot. ID diganti `b3c4d5e6f7a8`, dan sekarang ada
`test_migration_graph.py` yang menolak ID duplikat, head ganda, rantai
melingkar, dan `down_revision` menggantung.

### 2. Kolom `usage` berisi teks `null`

Sudah didokumentasikan di bagian periode: `usage IS NOT NULL` benar untuk 5.241
baris yang tidak punya token. Semua query harus memeriksa keberadaan field
token, bukan keberadaan kolom.

## Verifikasi

| Lapis | Hasil |
|---|---|
| Unit test | 53 lolos (26 periode + 21 recorder + 6 graf migrasi) |
| Migrasi pada salinan DB | tabel + indeks terbentuk, backfill identik |
| Backfill | 282 baris, 126.160.143 token, cocok baseline |
| E2E API key | request tercatat `source='api'` dengan token provider |
| Type check frontend | bersih pada file yang diubah |

## Angka hasil

Setelah patch, panel menampilkan pemisahan per entry point:

```
By entry point
  Chat      126.160.143  (282)
  API key     ...        (...)
```

Angka `API key` inilah yang sebelumnya **tidak ada sama sekali** — bukan salah
hitung, tapi tidak pernah dicatat.

## Masalah

Panel `Settings → Usage` menampilkan satu angka bernama **Lifetime tokens**, tapi
angka itu tidak mencakup seluruh riwayat akun. Tiga cacat terpisah, semuanya
terukur pada database produksi (30 Okt 2026, user `4e20bdc8`):

| Cacat | Bukti |
|---|---|
| Sebagian besar pesan tidak punya data token | 269 dari 5.510 pesan assistant (4,9%) |
| Label "lifetime" menyesatkan | data token hanya ada di Sep–Okt 2026, bukan sejak 2023 |
| Jendela waktu tidak konsisten dalam satu kartu | `messages` dari 730 hari, `lifetime_tokens` dari seluruh waktu |

Cacat ketiga yang paling halus. Di `routers/users.py`:

```python
lifetime_summary = ...get_user_usage_summary(user.id)                    # tanpa batas waktu
period_summary   = ...get_user_usage_summary(user.id, period_start, ...)  # 730 hari
...
lifetime_tokens=lifetime_summary['total_tokens'],   # ← seluruh waktu
messages=period_summary['messages'],                # ← 730 hari
```

Akibatnya 3.527 pesan (2023-09 s/d 2024-10) masuk ke penyebut tapi tidak ke
pembilang. Angka di kartu yang sama memakai jendela waktu berbeda.

## Yang tidak bermasalah

Dua kecurigaan awal terbukti **bukan** bug, dan penting dicatat supaya tidak
"diperbaiki" lagi:

1. **`coalesce` membungkus `SUM`** — terlihat salah, tapi hasilnya identik
   dengan `coalesce` per baris. Selisih 0.
2. **`total_tokens` ≠ `prompt_tokens + completion_tokens`** — bukan inkonsistensi.
   Open WebUI menyimpan dua sistem penomoran sekaligus:

   ```
   prompt_tokens: 116.980   ← hanya bagian non-cache
   completion_tokens: 5.140
   total_tokens: 224.210    ← angka provider, termasuk cache

   input_tokens: 219.040    ← 116.980 + 100.160 cached
   output_tokens: 5.170
   ```

   Divalidasi: `input_tokens + output_tokens == total_tokens` untuk **269 dari
   269** pesan. Yang benar adalah pasangan `input_tokens`/`output_tokens`.

## Yang ditambahkan

### Backend

`models/chat_messages.py`:

- `_token_columns()` sekarang mengembalikan tiga nilai: input, output, **cached**.
  Cache dibaca dari tiga tempat karena provider tidak seragam:
  `cached_tokens`, `cache_read_input_tokens`, `prompt_tokens_details.cached_tokens`.
- `get_user_usage_buckets()` — agregasi per hari yang **mempertahankan pemisahan
  token**. `get_user_daily_usage()` yang lama menggabung semua token jadi satu
  angka, cukup untuk heatmap tapi tidak bisa menjawab "berapa yang cache".
- `get_user_usage_summary()` sekarang ikut mengembalikan `cached_tokens`.

`routers/users.py`:

- `_rollup_buckets()` — melipat baris harian ke minggu/bulan.
- `_cache_stats()` — rasio cache, dengan penjaga pembagi nol.
- `_messages_with_usage()` / `_first_usage_timestamp()` — cakupan data.
- Tiga field baru di `UserUsageResponse`: `buckets`, `cache`, `coverage`.

### Aturan yang dijaga

**Cache adalah subset dari input, bukan tambahan.** Menjumlahkannya ke total
akan menghitung ganda. Karena itu `hit_ratio = cached / input`, dan
`total_tokens` tetap `input + output`. Ada test yang mengunci ini.

**Semua field baru aditif.** Field lama tidak diubah bentuknya. Frontend lama
tetap jalan, dan image yang di-rollback tidak memecah API. Frontend baru
memakai `usage.buckets` bila ada, dan jatuh kembali ke angka heatmap bila tidak.

**Agregasi dilakukan sekali.** Minggu = jumlah harinya, bulan = jumlah
minggunya. Tidak ada query kedua, sehingga tidak mungkin antar-granularitas
saling bertentangan.

**`chats` dijumlahkan, tidak di-dedup antar hari.** Chat yang melewati dua hari
dihitung sekali per hari, sama seperti heatmap yang sudah ada. De-duplikasi di
sini akan membuat kartu periode berbeda dengan heatmap di panel yang sama.

### Frontend

`Settings/Usage.svelte`:

- Pemilih periode: Hari ini / Minggu ini / Bulan ini / Sepanjang waktu.
- Kartu: total token, input, output, rasio cache.
- Peringatan cakupan: "data token hanya tercatat sejak <tanggal> — N% balasan
  punya hitungan token", tampil hanya bila cakupan < 100%.
- Label "Lifetime tokens" diganti "Total tokens (since <tanggal>)" bila tanggal
  pertama data token diketahui.

## Verifikasi

`backend/open_webui/test/test_usage_buckets.py` — 23 test, semuanya lolos.
Yang dikunci: batas minggu ISO (Senin–Minggu), batas bulan termasuk Februari
tahun kabisat, cache tidak masuk total, pembagi nol, dan pengurutan bucket.

Test memuat fungsi murni lewat AST, bukan `import`, karena
`open_webui/__init__.py` mengimpor `typer` dan akan menyeret seluruh aplikasi.

## Angka hasil (30 Okt 2026)

Rollup dari database produksi:

| Periode | Pesan | Input | Output | Total |
|---|---|---|---|---|
| 2026-10-30 | 12 | 1.871.023 | 28.263 | 1.899.286 |
| W44 | 26 | 2.920.133 | 68.242 | 2.988.375 |
| W43 | 72 | 54.847.237 | 439.698 | 55.286.935 |
| 2026-10 | 225 | 89.368.879 | 1.097.800 | 90.466.679 |
| 2026-09 | 44 | 34.941.973 | 277.577 | 35.219.550 |

Total 125.686.229 — cocok persis dengan `lifetime_tokens` dari API, yang
membuktikan aritmetika rollup benar dan hanya lapisan presentasinya yang kurang.

## Batasan yang tersisa

Data token **tidak bisa dipulihkan** untuk pesan lama. Provider lama
(`gpt-4o`, `text-davinci-002-render-sha`, `gpt-5`) tidak mengirim `usage` dalam
responsnya, dan tidak ada estimasi fallback. Karena itu panel menampilkan
cakupan secara eksplisit alih-alih menyajikan sebagian data sebagai total penuh.

## Jebakan: kolom `usage` berisi teks `null`

Ditemukan saat verifikasi produksi v44 pertama. Query yang tampak benar:

```sql
where usage is not null    -- 5.510 baris lolos
```

Tapi 5.241 di antaranya berisi **string JSON `null`**, bukan SQL NULL:

```
usage IS NOT NULL        : 5.510
usage = 'null' (teks)    : 5.241
punya input_tokens       :   269
```

Akibatnya `coverage_ratio` terbaca **100%** padahal hanya 7,3% balasan yang
punya data token — angka yang justru menyesatkan, persis masalah yang fitur ini
hendak memperbaiki.

Perbaikannya: jangan pakai keberadaan kolom sebagai penanda, pakai keberadaan
field token.

```python
# salah
ChatMessage.usage.isnot(None).label('has_usage')
# benar
input_tokens.label('input_tokens')   # lalu cek `row.input_tokens is not None`
```

Ada test regresi yang mengunci perilaku ini (`test_rows_without_token_data_are_not_counted_as_covered`),
karena bug ini tidak terlihat dari struktur kode — hanya muncul pada data nyata.
