# Flacify — Hudební manager a stahovač ve FLAC kvalitě (16-bit / 44.1 kHz)

**Flacify** je multiplatformní aplikace (moderní Textual TUI + Rich CLI) v Pythonu pro vyhledávání alb, umělců a skladeb přes **Spotify Web API** (s automatickým fallbackem na **Deezer**, **YouTube / yt-dlp** a **DuckDuckGo**), správu paralelní fronty stahování, automatické převzorkování audia pomocí **FFmpeg** na standardní **16-bit / 44.1 kHz FLAC**, tagování metadat a vkládání obalů alb (**Mutagen + Pillow**) a ukládání do SQLite.

---

## Právní upozornění a DRM politika

> **Pouze pro osobní použití.**  
> Aplikace Flacify **nikdy neobchází ochranu DRM** ani neobsahuje dešifrovací klíče třetích stran.

- Komerční streamy chráněné DRM na platformách **Deezer** a **Tidal** jsou automaticky detekovány a zablokovány chybou `DRMProtectedError` (`DRM blokace`).
- U **yt-dlp** je před stažením zkontrolována přítomnost příznaků `is_drm` / `has_drm` — obsah s DRM ochranou je okamžitě odmítnut.
- Pokud je zdroj chráněn DRM, aplikace uživatele upozorní a nabídne:
  1. **Export odkazů bez stahování** (`.m3u`, `.json`, `.txt` s odkazy na Spotify / Deezer / Tidal / YouTube Music), nebo
  2. **Volitelný fallback na yt-dlp** (pouze pro nechráněný obsah, s převodem do 16-bit/44.1 kHz FLAC).
- Pro uživatelem provozované/licencované nešifrované servery lze volitelně nastavit `DEEZER_CUSTOM_FLAC_URL` nebo `TIDAL_CUSTOM_FLAC_URL`.

---

## Architektura systému

```mermaid
flowchart TD
    UI["Textual TUI / Rich CLI"] --> SS["SearchService"]
    UI --> DM["DownloadManager"]
    SS --> SP["SpotifyClient (OAuth2 + stránkování)"]
    SS -. fallback .-> DZ["DeezerProvider (veřejné API)"]
    SS -. fallback .-> YT["YtDlpProvider (YouTube Music)"]
    SS -. fallback .-> DDG["DuckDuckGoProvider"]
    SS <--> DB[("SQLiteRepository: cache, fronta, historie, nastavení")]
    DM <--> DB
    DM --> DZ
    DM --> TD["TidalProvider (OpenAPI v2)"]
    DM --> YT
    DM --> FF["AudioProcessor (FFmpeg -> 16bit / 44.1kHz FLAC)"]
    FF --> TG["FlacTagger (Mutagen Vorbis tags + Pillow JPEG cover)"]
    TG --> OUT["Hudba / {Umělec} / {Album} ({Rok}) / XX - {Skladba}.flac + .m3u"]
```

### Klíčové funkce
- **Vyhledávání & metadata:** Spotify Web API (včetně plného stránkování pro alba s 50+ skladbami a dávkového načítání ISRC), zobrazení názvu alba, umělce, roku vydání, počtu skladeb a true-color ASCII náhledu cover artu v TUI.
- **Paralelní fronta stahování:** Max 3 paralelní downloady (nastavitelné 1–5), pozastavení (`p`), obnovení (`r`), zrušení (`c`), opakování (`t`), hromadné dávkování pro velká alba.
- **Odolnost & navazování:** Automatické opakování (3× s exponenciálním zpožděním a respektem hlavičky `Retry-After` při HTTP 429), navazování přerušených HTTP stahování přes `.part` a hlavičku `Range`.
- **Audio & tagování:** Podpora **10 výstupních kvalit a formátů** (od **FLAC Hi-Res až 24-bit/192 kHz** bez umělého upsamplingu přes **FLAC 16-bit/44.1 kHz**, **ALAC `.m4a`**, nekomprimovaný **WAV** až po **MP3 320/192 kbps**, **Opus 256 kbps** a **AAC 256 kbps**), ověření přes `ffprobe`, zápis kompletních tagů (včetně MusicBrainz metadat) a vložení obalu alba (`cover.jpg`) do všech podporovaných formátů.
- **Deduplikace a export:** Normalizovaná detekce duplicit podle `název + umělec + délka (±3 s)` v SQLite i na disku; automatický export `.m3u` playlistu po dokončení alba.

---

## Požadavky a instalace

### Systémové závislosti
- **Python 3.11+** (vyvíjeno a testováno na Python 3.12)
- **uv** (správce balíčků a prostředí)
- **FFmpeg & FFprobe** dostupné v `PATH`

### Instalace ze zdrojového kódu a spuštění z libovolné složky

```bash
git clone https://github.com/Sedly12322/flacify.git
cd flacify
uv sync --python 3.12 --group dev

# Zpřístupnění příkazu `flacify` globálně v shellu (~/.local/bin):
ln -sf "$(pwd)/.venv/bin/flacify" ~/.local/bin/flacify
# nebo pomocí uv tool:
# uv tool install --editable . --python 3.12

# Globální konfigurace (platí odkudkoliv):
mkdir -p ~/.config/flacify
cp .env.example ~/.config/flacify/.env
```

---

## Konfigurace (`.env`)

Aplikace načítá konfiguraci z `~/.config/flacify/.env` (případně přepíše lokálním `.env` v aktuálním adresáři):

```dotenv
# Spotify Web API (https://developer.spotify.com/dashboard)
SPOTIFY_CLIENT_ID=vas_spotify_client_id
SPOTIFY_CLIENT_SECRET=vas_spotify_client_secret

# Deezer / Tidal (volitelné)
DEEZER_ARL=
TIDAL_CLIENT_ID=
TIDAL_CLIENT_SECRET=
TIDAL_ACCESS_TOKEN=

# Stahování a ukládání
OUTPUT_DIR=~/Hudba
MAX_CONCURRENT_DOWNLOADS=3
PREFERRED_SOURCE=deezer
SEARCH_PROVIDER=multi
AUDIO_QUALITY=flac_16_441
AUTO_YTDLP_FALLBACK=false
AUTO_EXPORT_M3U=true

# Databáze a logy
DB_PATH=~/.local/share/flacify/flacify.db
LOG_FILE=~/.local/share/flacify/logs/flacify.log
LOG_LEVEL=INFO
```

---

## Použití TUI (Textual)

Po instalaci do `PATH` spusťte odkudkoliv ze shellu:

```bash
flacify
# nebo explicitně:
flacify tui
```

### Možnosti kvality zvuku (`AUDIO_QUALITY` / `--quality`)

Kvalitu lze přepínat přímo v liště **Kam stáhnout**, v záložce **Nastavení**, v `.env` (`AUDIO_QUALITY`) nebo v CLI pomocí `--quality`:

| Profil | Popis | Formát | Poznámka |
| :--- | :--- | :--- | :--- |
| `flac_best` | FLAC Hi-Res (nejvyšší možná) | `.flac` | Ponechá originální Hi-Res až 24-bit/192 kHz (bez falešného upsamplingu) |
| `flac_24_96` | FLAC Hi-Res | `.flac` | Max 24-bit / 96 kHz |
| `flac_24_48` | FLAC Studio | `.flac` | Max 24-bit / 48 kHz |
| `flac_16_441` | FLAC CD kvalita *(výchozí)* | `.flac` | Standardní 16-bit / 44.1 kHz |
| `alac` | Apple Lossless | `.m4a` | Až 24-bit / 96 kHz |
| `wav` | WAV nekomprimované PCM | `.wav` | `pcm_s24le` / `pcm_s16le`, až 96 kHz |
| `mp3_320` | MP3 320 kbps CBR | `.mp3` | `libmp3lame`, ID3 tagy + cover |
| `mp3_192` | MP3 192 kbps CBR | `.mp3` | `libmp3lame`, ID3 tagy + cover |
| `opus_256` | Opus 256 kbps | `.opus` | `libopus` 48 kHz, Vorbis tagy + cover |
| `aac_256` | AAC 256 kbps | `.m4a` | `aac`, MP4 atomy + cover |

### Záložky a klávesové zkratky
- **Vyhledávání:** Zadání dotazu (Album / Skladba / Umělec), rychlý výběr vyhledávače metadat (**Multi (iTunes + Deezer + MusicBrainz)**, **iTunes / Apple Music**, **MusicBrainz**, **Deezer**, **Spotify**, **YouTube / yt-dlp**, **DuckDuckGo**), lišta **Kam stáhnout** s výběrem cílové složky (`Vybrat složku…`), rychlou předvolbou (`~/Hudba`), **rychlým výběrem kvality zvuku** a živým náhledem přesné cílové cesty (`Cíl uložení: ...`), **plnorozlišovací pixelový náhled obalu alba** (automaticky přes **Kitty Graphics Protocol / TGP** nebo **Sixel**, s plynulým fallbackem na Unicode půlbloky v terminálech bez grafiky), zvětšení (`v`) včetně tlačítka **Otevřít v prohlížeči**, tracklist a tlačítka *Stáhnout album*, *Stáhnout skladbu*, *Zvětšit obal [v]*, *Exportovat odkazy*.
- **Fronta:** Průběh každé skladby, souhrnný banner (`Staženo X/Y skladeb ve FLAC kvalitě`), přímý přechod do *FLAC Checker* pro ověření staženého souboru, ovládání zkratkami:
  - `v` — Zvětšit obal alba (modal náhled)
  - `p` — Pozastavit vybranou položku
  - `r` — Obnovit pozastavenou položku
  - `c` — Zrušit stahování
  - `t` — Opakovat stažení
  - `y` — Povolit a zkusit fallback přes `yt-dlp`
  - `e` — Exportovat `.m3u` playlist / odkazy
  - `x` — Vyčistit dokončené položky
  - `q` — Ukončit aplikaci
- **FLAC Checker:** Spektrální analýza (STFT pomocí `numpy` + `ffmpeg`) pro odhalení falešných transkódů z MP3/AAC, zobrazení frekvenčního ořezu (Cutoff vs Nyquist), Peak/RMS/Clipping, tagů, obalu, vykreslení barevného **spektrogramu** přímo v TUI a možnost uložení vysokorozlišovacího PNG spektrogramu (`Uložit PNG`).
- **Nastavení:** Výběr výstupní složky (včetně dialogu `Vybrat…`), **Vyhledávač metadat** (`multi` / `itunes` / `musicbrainz` / `deezer` / `spotify` / `yt-dlp` / `duckduckgo`), **Kvalita zvuku** (`flac_best`, `flac_24_96`, `flac_24_48`, `flac_16_441`, `alac`, `wav`, `mp3_320`, `mp3_192`, `opus_256`, `aac_256`), počet paralelních downloadů (1–5), preferovaný zdroj audia (`deezer` / `tidal` / `yt-dlp`), přepínače auto-fallbacku a auto-exportu `.m3u` + přehled historie stažených skladeb.

### Náhledy TUI (SVG z Textual pilot testu)

- Vyhledávání, cílová složka a obal alba: [docs/screenshots/tui_preview.svg](docs/screenshots/tui_preview.svg)
- Fronta stahování: [docs/screenshots/tui_queue.svg](docs/screenshots/tui_queue.svg)
- FLAC Checker se spektrogramem: [docs/screenshots/tui_checker.svg](docs/screenshots/tui_checker.svg)

---

## Použití CLI a ukázky výstupu

### 1. Vyhledávání alba (`flacify search`)

```bash
flacify search "Pink Floyd The Dark Side of the Moon" --provider multi --limit 5
# nebo konkrétní vyhledávač: --provider itunes / musicbrainz / deezer / spotify
```

Skutečný terminálový výstup:

```text
╭─────────────────────────────── Flacify v1.0.0 ───────────────────────────────╮
│ Pouze pro osobní použití. Komerční DRM streamy jsou automaticky blokovány    │
│ bez obcházení ochrany.                                                       │
╰──────────────────────────────────────────────────────────────────────────────╯
Poznámka: Spotify klíče nejsou nastaveny — použit fallback
      Výsledky vyhledávání (deezer): Pink Floyd The Dark Side of the Moon       
┏━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━┳━━━━━┳━━━━━━━━━┓
┃ # ┃ Album                                       ┃ Umělec     ┃ Rok ┃ Skladeb ┃
┡━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━╇━━━━━╇━━━━━━━━━┩
│ 1 │ The Dark Side of the Moon                   │ Pink Floyd │  -  │      10 │
│ 2 │ The Dark Side Of The Moon (50th             │ Pink Floyd │  -  │      10 │
│   │ Anniversary) [2023 Remaster]                │            │     │         │
│ 3 │ The Dark Side Of The Moon (Live at Wembley  │ Pink Floyd │  -  │      10 │
│   │ 1974) [2023 Master]                         │            │     │         │
└───┴─────────────────────────────────────────────┴────────────┴─────┴─────────┘
```

### 2. Stažení alba (`flacify download`)

```bash
flacify download "Pink Floyd The Dark Side of the Moon" --quality flac_best --allow-ytdlp-fallback
# Další možnosti kvality: --quality flac_16_441 | flac_24_96 | flac_24_48 | alac | wav | mp3_320 | mp3_192 | opus_256 | aac_256
```

Po dokončení aplikace uloží soubory ve struktuře:

```text
Hudba/
└── Pink Floyd/
    └── The Dark Side of the Moon (1973)/
        ├── cover.jpg
        ├── The Dark Side of the Moon.m3u
        ├── 01 - Speak to Me.flac
        └── ...
```

### 3. Export odkazů bez stahování (`flacify export`)

```bash
uv run --python 3.12 flacify export "Pink Floyd The Dark Side of the Moon" --format json --output dsotm_links.json
```

Podporované formáty: `m3u`, `json`, `txt`.

### 4. Ověření FLAC kvality, tagů a spektrogramu (`flacify verify`)

```bash
uv run --python 3.12 flacify verify "Hudba/Pink Floyd/The Dark Side of the Moon (1973)" --spectrogram
```

Skutečný terminálový výstup:

```text
                   FLAC Checker & Ověření kvality (1 souborů)                   
┏━━━━━━━━━━━━━┳━━━━━━━┳━━━━━━━━━━━━┳━━━━━━━━━━┳━━━━━━━━━━━━━┳━━━━━━━┳━━━━━━━━━━┓
┃             ┃       ┃            ┃          ┃ Tagy (Title ┃       ┃          ┃
┃             ┃       ┃            ┃          ┃ / Artist /  ┃       ┃          ┃
┃ Soubor      ┃ Kodek ┃ Kvalita    ┃   Cutoff ┃ Album)      ┃ Cover ┃ Verdikt  ┃
┡━━━━━━━━━━━━━╇━━━━━━━╇━━━━━━━━━━━━╇━━━━━━━━━━╇━━━━━━━━━━━━━╇━━━━━━━╇━━━━━━━━━━┩
│ 04 -        │ FLAC  │ 16bit /    │ 22.1 kHz │ Time / Pink │  ANO  │ LOSSLESS │
│ Time.flac   │       │ 44100Hz    │          │ Floyd / The │       │          │
│             │       │            │          │ Dark Side   │       │          │
│             │       │            │          │ of the Moon │       │          │
└─────────────┴───────┴────────────┴──────────┴─────────────┴───────┴──────────┘
```

Pro uložení PNG spektrogramu do souboru použijte `--save-png vystup.png`.

---

## Testování

Kompletní testovací sada pokrývá FFmpeg převzorkování, Mutagen tagování, SQLite cache a deduplikaci, Spotify stránkování (55 skladeb), blokování DRM napříč všemi providery, HTTP `Range` navazování, paralelní frontu, export `.m3u` i Textual TUI:

```bash
uv run --python 3.12 pytest -v
```

---

## Balení a build (Windows / macOS / Linux)

Samostatný spustitelný binární soubor lze sestavit pomocí **PyInstaller**:

```bash
./packaging/build.sh
# Výstup: dist/flacify (na Windows dist/flacify.exe)
```

Nebo ručně na jakékoliv platformě:

```bash
uv sync --python 3.12 --group dev
uv run --python 3.12 pyinstaller --clean --noconfirm packaging/flacify.spec
```

Automatizovaný CI/CD pipeline pro **Ubuntu**, **macOS** i **Windows** je definován v [.github/workflows/build.yml](.github/workflows/build.yml).
