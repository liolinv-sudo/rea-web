# rea-web

En webbsida för att "rea":a videor, byggd ovanpå [rea-video](https://github.com/JuneYaooo/rea-video)
(Apache-2.0). Ladda upp en video och få en rapport om hur den gjordes: klipp för klipp, inspelad,
AI-genererad eller kodad, plus ljud, text och hur du gör om den.

Projektet har två delar som fungerar var för sig:

| Del | Vad den gör | Behöver |
|---|---|---|
| `server/` + `web/` | Webbapp: ladda upp (eller klistra in en länk), följ jobbet, öppna rapporten | Python 3.10+, ffmpeg, rea-video |
| `site/` | Statisk sida som visar färdiga rapporter, passar GitHub Pages | Ingenting |

Servern använder bara Pythons standardbibliotek. Själva analysen görs av `rea-video`.

## Köra lokalt

```bash
# 1. Installera rea-video (kräver ffmpeg och Python 3.10+)
git clone https://github.com/JuneYaooo/rea-video
bash rea-video/scripts/install_skill.sh      # ger kommandot `rea-video`

# 2. Starta webbappen
git clone <ditt-repo> rea-web && cd rea-web
python3 server/app.py                        # öppna http://127.0.0.1:8000
```

Om `rea-video` inte ligger i din PATH: `REA_VIDEO_CMD=/sökväg/till/rea-video python3 server/app.py`.

## Docker

```bash
docker build -t rea-web .
docker run -p 8000:8000 -v rea-data:/data -e REA_WEB_TOKEN=välj-en-lång-kod rea-web
```

Första analysen laddar ner ljudmodeller (ca 220 MB) som sparas i volymen.

## Inställningar (miljövariabler)

| Variabel | Standard | Betydelse |
|---|---|---|
| `REA_VIDEO_CMD` | `rea-video` | Kommandot som körs |
| `REA_WEB_TOKEN` | *(av)* | Åtkomstkod. **Sätt den om servern nås utifrån.** |
| `REA_WEB_HOST` / `REA_WEB_PORT` | `127.0.0.1` / `8000` | Adress |
| `REA_WEB_DATA` | `./data` | Var uppladdningar och resultat sparas |
| `REA_MAX_UPLOAD_MB` | `500` | Största uppladdning |
| `REA_JOB_TIMEOUT` | `3600` | Sekunder per jobb |
| `REA_WORKERS` | `1` | Samtidiga analyser |
| `REA_ENV_FILE`, `REA_USE_VLM=1` | | Koppla in en bildseende modell (Gemini m.fl.) för säkrare "inspelad/AI"-bedömning |

Länkfältet (YouTube m.fl.) visas bara om `yt-dlp` är installerat på servern. Utan det: ladda upp filen.

## Publicera rapporter på en statisk sida (GitHub Pages)

```bash
python3 scripts/publish_report.py data/jobs/<jobb-id>/out --title "Min video"
git add site && git commit -m "Ny rapport" && git push
```

I repots inställningar: **Settings → Pages → Source: GitHub Actions**. Arbetsflödet
`.github/workflows/pages.yml` publicerar mappen `site/` vid varje push. Skriptet kopierar bara
rapporten och dess bilder (inte `breakdown.json`, ljudspår eller dina sökvägar).

## Utan bildseende modell

Utan VLM och utan en agent som granskar bilderna kan verktyget inte avgöra säkert om ett klipp är
inspelat eller AI-genererat; rapporten säger då det rakt ut. Se rea-videos README för hur du
kopplar in en modell eller gör granskningen med en agent (`rea-video review`).

## Säkerhet

- Uppladdningar valideras (endast videoändelser, filnamn rensas, storleksgräns).
- Rapporterna serveras med en innehållspolicy som stänger av JavaScript, eftersom texten i dem
  kommer från videon.
- Servern har ingen användarhantering, bara en delad kod. Lägg den bakom HTTPS (t.ex. en
  omvänd proxy) om den ska nås över internet.
- Ladda bara upp material du har rätt att analysera. rea-video är till för att lära sig struktur
  och teknik, inte för att återpublicera andras klipp.

## Tester

```bash
python3 -m unittest discover -s tests -v
```
