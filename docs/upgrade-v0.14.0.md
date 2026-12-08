# Rencana upgrade fork Open WebUI: custom-v0.12.0 → v0.14.0

Tanggal analisis: 2026-12-08. Status: **analisis selesai, port belum dimulai.**

## 0. Kondisi awal & pengaman (sudah dilakukan)

| Item | Nilai |
|---|---|
| Produksi | Oracle Batam `ubuntu@168.110.223.198`, rootless podman `open-webui`, image `open-webui-custom:v0.12.0-reasoning-placeholder-arm64-v60`, `127.0.0.1:3000→8080`, di belakang cloudflare-tunnel, DB SQLite `/app/backend/data/webui.db` |
| Build | lokal x86_64, `docker buildx` builder `arm64builder` |
| Fork | `custom-v0.12.0` = v0.12.0 + 39 commit kustom; **16 commit belum di-push** ke `danisec` |
| Upstream | v0.12.0→v0.14.0: 2.620 commit, 1.232 file, 25+ migrasi baru |
| Backup | tag `backup/custom-v0.12.0-pre-v0.14.0`; bundle `~/backups/open-webui/custom-v0.12.0-20261208.bundle` (terverifikasi) |
| Worktree kerja | `/home/dani/AI-agent/open-webui-v0.14.0`, branch `custom-v0.14.0` dari tag `v0.14.0` (rerere aktif) |

Uji cherry-pick mentah: 4 bersih, 35 konflik. **Strategi: re-implement per tema di `custom-v0.14.0`, bukan cherry-pick buta.** Branch `custom-v0.12.0` tidak pernah diubah.

## Progres port (branch `custom-v0.14.0`)

Status: **port kode selesai** (2026-12-08). Belum di-build sebagai image, belum di-deploy.

- [x] Hotfix `import json` di `custom-v0.12.0` (b24d19aff), di-push ke `danisec` bersama tag backup
- [x] Build, UX kecil, OAuth opt-in, Turnstile
- [x] Migrasi kustom + revisi merge `c37a429be9d4` — diuji pada salinan DB produksi (21 migrasi + merge, 23 dtk, ~240 MB, 10.823 pesan identik)
- [x] Koneksi: proxy + rotasi key di semua jalur OpenAI/Anthropic (+ signing Bedrock, relay Tether aman), rotator, User-Agent, diagnosa test (max_tokens 16), delete permanen, alias share; lock: hanya `aiohttp-socks 0.10.1` + `python-socks 2.8.2`
- [x] Reasoning (1 helper bersama, deteksi pada batas kata + `base_model_id`), DSML (index per call), footer filter (strip sebelum simpan DB; buffer ekor untuk klien API streaming, termasuk Responses; pola RDHX ditambahkan)
- [x] Usage (`_token_columns` tetap 2 nilai, cache rate ≤100%), api_usage (catat 4xx/5xx JSONResponse, traffic machine)
- [x] LightRAG via Machines (salin body stream, `LIGHTRAG_INDEX_MAX_MB`, path hapus-chat dari `chat_message`)
- [x] Audio/TTS (6 fitur, cache key mencakup fix #35312), Read Aloud, voice, Live2D (VRM & Live2D tidak tampil bersamaan, satu AudioContext)
- [x] i18n (`i18n:parse` sekali, hanya menambah key), docs arsitektur
- [x] Verifikasi: **215 tes backend lulus**, `import open_webui.main` OK, smoke test uvicorn (`/health`, `/health/db`, `/api/config` 200), `npm run build` OK, svelte-check 5425 error (< baseline upstream 5465; tidak ada error baru selain pola `$i18n` upstream)

Keputusan yang diambil saat port (perlu diketahui):
- `OPENAI_RESPONSE_FILTERS` kini **env-only**; row DB `openai.response_filters` lama (hanya pola howtofix) tidak dipakai lagi, default kode = howtofix + RDHX.
- Fallback upload ke machine filesystem pertama saat user belum memilih machine **tidak** di-port (melanggar scoping machine v0.14) — cek di staging.
- Read Aloud: kalimat gagal di-skip (perilaku fork), beda dengan upstream yang berhenti.
- Model Test kirim `max_tokens` 16 (OpenAI Responses menolak < 16).
- Pesan diagnosa masih berbahasa Indonesia (seperti fork).

## 1. Temuan kritis (wajib ditangani)

1. **Alembic dua head → container gagal start.** Kustom `b8f2c6d91a04→c7d8e9f0a1b2→b3c4d5e6f7a8`, upstream `b8f2c6d91a04→c92da83b017f→…→3b7e1c9a5f20`. Startup memanggil `command.upgrade(cfg,'head')` (`config.py:78`). Solusi: **pertahankan rantai kustom apa adanya** + tambah revisi merge `down_revision=('3b7e1c9a5f20','b3c4d5e6f7a8')`. **Jangan** re-point `c7d8e9f0a1b2` ke head upstream — DB produksi yang sudah di `b3c4d5e6f7a8` akan menganggap dirinya "head" dan melewati semua migrasi upstream (pindah chat history, hash API key).
2. **Chat history pindah ke tabel `chat_message` (0.13.5)** — migrasi data satu arah. Rollback = restore backup DB, bukan `alembic downgrade`.
3. **Lock file Python ber-hash (0.13.4).** `aiohttp-socks` (proxy per-koneksi) harus masuk `requirements.txt` + `requirements-slim.txt` lalu `backend/update-locks.sh`; kalau tidak, hilang diam-diam dan baru error saat request SOCKS.
4. **`_token_columns` (usage)** — versi kustom mengembalikan 3 nilai; admin analytics v0.14 (`analytics_sessions.py:86,271,531`) membongkar 2 → crash. Buat helper cached-token terpisah.
5. **Hook LightRAG terminal upload** — `routers/terminals.py` hilang (→ `routers/machines.py`), body upload kini di-stream, `chat.chat['history']` kosong pasca-migrasi → hook & cleanup berhenti diam-diam. Perlu rewrite.

## 2. Bug laten di produksi saat ini (custom-v0.12.0)

- `config.py:363` memakai `json.loads` tanpa `import json` → set env `OPENAI_RESPONSE_FILTERS` = crash startup.
- Footer filter tidak efektif untuk klien API streaming (frame `chat:message` dikirim setelah `[DONE]`); terbukti footer "Free AI access by RDHX…" tetap tampil di OpenCode (provider `owui`). Juga footer tersimpan ke DB sebelum di-strip.
- DSML: semua tool call diberi `index: 0` → beberapa call digabung jadi satu.
- Round-robin key skew di `/api/v1/messages` (dipanggil 2× per request).
- Deteksi reasoning by-name terlalu luas (`r1`, `reasoning` cocok ke mis. `grok-4-fast-reasoning`) → kirim `reasoning_content: '...'` palsu.

## 3. Verdict per commit

**Drop:** `307911305` patches/, `7c84d64ec` Node heap (upstream sudah), hunk pyodide-lock di `dec5da1a9`, separuh `ac235f663` (forced final answer sudah upstream), semua hunk `translation.json`. **Kemungkinan drop:** `c1561a725` (palet kini token `base-*`; cek visual), `82972e406` (upstream sudah tidak menghapus sesi OAuth saat gagal; opsional sisakan retry kecil).

| Tema | Commit | Target v0.14.0 | Sulit |
|---|---|---|---|
| Build | e8917719b jbig2dec, f4d17f45e sourcemap | Dockerfile:153, vite.config.ts:62 | rendah |
| UX kecil | 8d7d17921, 0e212d29b (sebagian upstream), 1c307e311, 451da69d5 | MessageInput:1135, SettingsModal:506/1169, Chat.svelte:1266, IntegrationsMenu | rendah |
| Auth | 24aaf405a Turnstile | auths.py signin ~:776; cek interaksi MFA baru | rendah |
| Koneksi | bd1390f2f proxy+rotasi key | **semua** call site `routers/openai.py` (:96, :376, :463, :593, :863, :1043, :1650, :1808, :1937, :2061); wajib bawa `middlewares=(sign_aws_request,)`; jangan timpa RelayClient Tether | **tinggi** |
| Koneksi | 4e19d19b1 + ac0509647 + d65352034 rotator; f40d773bd UA | rotator.py baru, headers.py:178 | sedang |
| Model | 98937f458 + 96feedc00 + 91335f345 test/diagnosa; 091f2bc5c delete; 10757d88e alias share | routers/models.py; Chat.svelte :418 & :3374 | sedang |
| Reasoning | squash 89cfe9883, 2f7c1648b, 6e27ba3a2, 89c9d6938, a789db46c, d66d7daf0, 86008edd7 → 1 commit | middleware.py:2204 `get_reasoning_format`, misc.py:508 `flush_pending`, openai.py:1621; satu helper + konstanta bersama; cek `base_model_id` | sedang |
| DSML | ac235f663 (normalizer saja, fix index) | utils/dsml.py, utils/chat.py:244 | rendah |
| Footer | 5c47e06ef (+ fix import json, strip sebelum upsert, sadar Responses API) | middleware.py:4397, :6933, :7060 | sedang |
| Usage | 4700708f8, 0e940046f, 441efeda0, becb071f5 | chat_messages.py, users.py:786, openai.py:1464 (+ tangkap JSONResponse 4xx/5xx), filter `created_at>0` | sedang |
| LightRAG | 11b1e33ab rewrite | machines.py `_proxy_machine` :611, route sebelum catch-all :589, baca file dari ChatMessages, config `machines.connections` | **tinggi** |
| Audio | 9df14a45f (6 fitur), 1c207adb8 | audio/__init__.py :763-850 `_write_tts_cache`; port `audio.ts` final, bukan per-diff; cache key ikut azure format/base URL | **tinggi** |
| Live2D | 240f7f245 | jalur avatar terpisah di samping `VoiceAvatar` (CallOverlay:1019); cegah dua avatar & AudioContext ganda | **tinggi** |

**i18n:** pakai locale v0.14.0 apa adanya → di akhir `npm run i18n:parse` sekali → isi ulang 14 nilai id-ID kustom via skrip.
**package-lock:** jangan merge; dari lock v0.14.0 jalankan `ONNXRUNTIME_NODE_INSTALL_CUDA=skip npm install pixi.js@7.4.3 pixi-live2d-display-lipsyncpatch@0.5.0-ls-8 fflate@^0.8.2`.

## 4. Urutan kerja (commit atomik, tanpa GPG)

1. Build (jbig2dec, sourcemap) → 2. migrasi kustom + **revisi merge** (`alembic heads` = 1) → 3. UX kecil + Turnstile → 4. koneksi (proxy → rotator → UA → diagnosa → delete → alias) + regen lock Python → 5. reasoning squash + DSML + footer → 6. usage → 7. LightRAG/machines → 8. audio → 9. Live2D + npm lock → 10. i18n → 11. docs.

Setiap tahap: `npm run lint`/`format`, `pytest` backend terkait, `npm run build`.

## 5. Verifikasi sebelum produksi

- [ ] `alembic heads` satu head; uji `upgrade head` pada **salinan** `webui.db` produksi (catat durasi konversi chat_message).
- [ ] Build image arm64 tag baru (mis. `open-webui-custom:v0.14.0-arm64-v1`), image lama tetap disimpan.
- [ ] Staging di Oracle: container kedua, port lain, volume = salinan data.
- [ ] Smoke test: login + Turnstile, chat DeepSeek (reasoning + tool call), OpenCode via API key, rotator & proxy, usage, upload terminal → LightRAG, TTS/STT, Live2D, admin analytics.

## 6. Hasil cek produksi (read-only, 2026-12-08)

Deploy: quadlet `~/.config/containers/systemd/open-webui.container` (user `ubuntu`), image dari registry `100.100.89.87:5000`, volume `open-webui` → `/app/backend/data`, `--memory=3g`, network `cloudflare-tunnel_default`, secret via podman secret. Host aarch64, 2 vCPU, RAM 11 GiB (avail ~3 GiB), disk 35 GB bebas.

| Cek | Hasil | Dampak |
|---|---|---|
| `alembic_version` | `b3c4d5e6f7a8` | sesuai — revisi merge akan bekerja |
| Data | 205 chat (JSON 57,6 MB, terbesar 6,1 MB), 10.835 `chat_message`, 4 user, 6.880 `api_usage`, 16 `terminal_upload`, 1 API key | konversi chat history cepat; aman dalam limit 3 GB |
| Functions | 3, semua sudah `async def` | aturan async 0.14 aman |
| Direct connections / webhook / image gen / Docling | semua off / tidak dipakai | tidak berdampak |
| **Open Terminal** | `open-terminal-multi` **0.14.2** (+4 container slim) | v0.14 butuh **≥0.17.21** (`utils/machines/managed.py:33`) → upgrade Open Terminal bersamaan |
| **Function `chat_file_cleanup`** (event) | baca `Config.get('terminal_server.connections')` + `data.terminal_paths` | v0.14 me-rename key jadi `machines.connections` (`config.py:377`) → cleanup **diam-diam berhenti**. Ubah function: baca `machines.connections` dengan fallback key lama; `terminal_paths` bergantung pada port 11b1e33ab |
| Function `terminal_upload_registry` (filter) | tulis tabel `terminal_upload` | tetap jalan (tabel dipertahankan) |
| Function `auto_file_render` (filter) | `Chats.add_message_files_by_id_and_message_id` | masih ada di v0.14 (`models/chats.py:1472`) — tes ulang |
| API key | 1 key | tetap valid setelah di-hash; pastikan klien (OpenCode) sudah menyimpannya |

Backup DB lama sudah menumpuk di data dir & `~/backups` (mis. `webui-backup-prehardening.db`, `webui.db.pre-automation-cleanup-*`) — rapikan setelah cutover sukses.

## 7. Cutover & rollback

Cutover (satu instance; rolling update tidak didukung):
0. Prasyarat: Open Terminal ≥0.17.21 untuk `open-terminal-*`; function `chat_file_cleanup` → `docs/cutover/chat_file_cleanup.py` (v1.4.0, aman dipasang **sebelum** upgrade karena fallback ke key lama); `lightrag-bridge.py` (host LightRAG) harus membaca `machines.connections` dengan fallback `terminal_server.connections`; CSP (bila diset) perlu `'wasm-unsafe-eval'` untuk Live2D.
1. Push image `100.100.89.87:5000/open-webui-custom:v0.14.0-arm64-v1`; `podman pull` di Oracle (image lama tetap ada).
2. Upgrade container Open Terminal ke ≥0.17.21; update function `chat_file_cleanup` (fallback `machines.connections`).
3. `systemctl --user stop open-webui` → arsip volume utuh: `podman volume export open-webui -o ~/backups/open-webui-vol-pre-v0.14.0.tar` (DB sudah tertutup, WAL ter-checkpoint).
4. Salin quadlet ke `.bak.pre-v0.14.0`, ganti hanya baris `Image=`, `systemctl --user daemon-reload && systemctl --user start open-webui`.
5. `podman logs -f open-webui` sampai migrasi selesai; cek `alembic_version` = id revisi merge; jalankan smoke test.

Rollback: stop → `podman volume import open-webui ~/backups/open-webui-vol-pre-v0.14.0.tar` (setelah volume dikosongkan) → kembalikan quadlet `.bak` → start image `…-arm64-v60`. **Jangan** `alembic downgrade`.
