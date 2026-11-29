# Padelbaan-checker rond Soest

Checkt elke 10 minuten bij **De Geeren Baarn** (KNLTB Meet & Play), **Peakz Amersfoort**
(Foys) en **Sportcentrum Kees Bilthoven** (Bookaball) of er een **indoor dubbelbaan**
(geen single court) vrij is op de ingestelde dagen en starttijden (standaard **woensdag of
donderdag**, begintijd **20:00, 20:30 of 21:00**), binnen het boekingsvenster van elke club. Nieuwe vrije banen worden in Slack gemeld; dezelfde
baan wordt pas opnieuw gemeld als hij tussendoor bezet is geweest.

## Hoe het draait
GitHub Actions (`.github/workflows/padel-check.yml`) draait het script elke 10 minuten.
De Slack Incoming Webhook staat als repository secret `SLACK_WEBHOOK_URL`.
`state.json` onthoudt welke banen al gemeld zijn en wordt door de workflow teruggecommit.

- Handmatig draaien: tab **Actions** → *Padelbaan-check De Geeren* → **Run workflow**,
  of `gh workflow run padel-check.yml`.
- Pauzeren: `gh workflow disable padel-check.yml` (weer aan: `enable`).

## Tijden instellen
Dagen en starttijden staan in `config.json` en gelden voor alle clubs. In de app tik je op
**Tijden**, kiest dagen en starttijden en tikt op **Opslaan**. De app start dan de workflow
`settings.yml`, die de invoer controleert, `config.json` bijwerkt en meteen een check draait.

Eenmalig nodig: een fine-grained GitHub-token (alleen repo padelbaan-scraper,
**Actions: Read and write**), dat je in de app plakt. Het blijft alleen op je telefoon.

## Boekvensters en herinneringen
| Club | Boeken gaat open |
|---|---|
| De Geeren | elke starttijd precies 10 dagen vooraf (wo 20:00 → 10 dagen eerder om 20:00) |
| Kees | 21 dagen vooraf, om 00:00 |
| Peakz | 28 dagen vooraf, om 00:00 |
| Plaza (Playtomic) | aangenomen 14 dagen vooraf, om 00:00 (niet te controleren) |

De checker kijkt bij elke club over het hele venster, dus banen die net boekbaar worden
worden ook gemeld (niet alleen banen die vrijkomen). Daarnaast zijn er **herinneringen**,
per club aan/uit te zetten in de app (**Tijden** → *Herinneringen*, opgeslagen in `config.json`):
- vlak voor elke opening (vanaf 25 min ervoor) een push, ook om middernacht;
- overdag (eerste run na 09:00) één overzicht in ntfy en Slack van wat er die dag/nacht opengaat.

`state.json` → `reminders_sent` voorkomt dubbele herinneringen. Test: `python3 padel_check.py --test-reminder`.
De app toont per avond bij clubs die nog niet open zijn wanneer dat wel kan.

## Pushmeldingen (ntfy)
Naast Slack stuurt het script bij nieuwe vrije banen een push via [ntfy](https://ntfy.sh).
Installeer de ntfy-app en abonneer je op het geheime topic uit `.env` (`NTFY_TOPIC`, ook
repository secret). Test: `python3 padel_check.py --test-ntfy`.

## App op je telefoon (PWA)
https://robigoal.github.io/padelbaan-scraper/ — toont de vrije banen uit `docs/slots.json`
met per baan een **Boek**-knop naar de boekpagina van die club op de juiste datum.
Plaza Padel Amersfoort en Laren (Playtomic) staan er alleen als snelkoppeling in:
Playtomic blokkeert geautomatiseerde toegang, dus die worden niet gecheckt.
Installeren: open de link in Safari → Deel → *Zet op beginscherm* (Android/Chrome: *App installeren*).
De app staat in `docs/` en wordt via GitHub Pages gehost.

## Lokaal
Zet `SLACK_WEBHOOK_URL=...` in `.env` (staat in `.gitignore`).
- `python3 padel_check.py --dry-run` — toont wat er vrij is, stuurt niets.
- `python3 padel_check.py --test-slack` — stuurt een testbericht.

Clubs, boekvensters en openingsregels staan bovenaan `padel_check.py`.
