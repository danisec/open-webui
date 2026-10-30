# Usage token: periode harian, mingguan, bulanan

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
