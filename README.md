# Company Data Import & Impressum Extraction Service

Extension of the Dockerized Flask + PostgreSQL video service with company CSV import and DeepSeek-powered Impressum/Imprint extraction.

## Components

- `schema.sql` — PostgreSQL schema (`videos` and `companies` tables)
- `web_service.py` — Flask service with Task 1 video endpoints and Task 3 company CSV import/read endpoints
- `impressum.py` — URL normalization, Impressum link discovery, token-budget optimization, DeepSeek JSON client, and status classification
- `enrich_companies.py` — Standalone CLI worker that enriches pending companies in PostgreSQL
- `companies.csv` — Sample input CSV (`nutrimmun GmbH`, `Barolo & Champagne GbR`)
- `Dockerfile`, `docker-compose.yml`, `apache.conf`, `entrypoint.sh`, `web_service.wsgi` — Docker deployment (`web` + `db`)
- `tests/` — Unit and endpoint tests (`pytest`)

## Setup

Copy `.env.example` to `.env` and set `DEEPSEEK_API_KEY`:

```bash
cp .env.example .env
```

Start the Docker stack:

```bash
docker compose up --build -d
```

## Web Endpoints

Existing video endpoints (`POST /upload`, `GET /get_video_url`, `GET /media/<filename>`, `GET /videos`, `GET /health`) remain unchanged.

| Method | Path | Description |
|---|---|---|
| `GET` | `/upload_companies` | Minimal HTML form to upload a `;`-delimited CSV |
| `POST` | `/upload_companies` | Import/upsert CSV rows by `company_name` without overwriting enrichment fields |
| `GET` | `/companies` | List all companies (optional `?status=N` or `?status=null` filter) |
| `GET` | `/companies/<company_name>` | Read a single company record (JSON) |

## Enrichment CLI

```bash
python enrich_companies.py [--company "nutrimmun GmbH"] [--limit N] [--status 0]
```

Status codes:
- `NULL` — imported, pending enrichment
- `0` (`OK`) — Impressum parsed and postal address (`postcode`, `city`, `street`, `house_no`) complete
- `1` (`NO_IMPRESSUM_LINK_FOUND`) — no Impressum/Imprint link on homepage
- `2` (`PARSING_FAILED`) — DeepSeek returned no usable fields (or unparseable/empty output after retries)
- `3` (`ADDRESS_INCOMPLETE`) — fields parsed, but address parts incomplete
- `4` (`ERROR`) — HTTP/network or DeepSeek API failure
- `5` (`NO_WEBSITE`) — empty `web` column

## Token Optimization (`impressum.py`)

Pages with visible text at or below `MAX_TEXT_CHARS = 8000` (≈ 2,000 tokens at `len(text) // 4`) are sent unchanged after removing `<head>`, `<script>`, `<style>`, `<nav>`, `<header>`, `<footer>`, `<form>`, `<svg>`, and `<noscript>`.

When text exceeds the threshold:
1. Strip boilerplate lines (cookie banners, copyright notices, navigation toggles, language selectors).
2. Locate the head anchor (`Impressum`, `Imprint`, `Angaben gemäß § 5 TMG/DDG`, `Anbieter`, `Diensteanbieter`) immediately preceding the densest cluster of legal signals (ignoring mega-menu links).
3. Locate the tail anchor from strong legal patterns (`+49`/`0049` phone, `DE\d{9}` VAT ID, email, `HRB`/`HRA`/`Amtsgericht`, statutory responsibility headers such as `Inhaltlich verantwortlich`, `Geschäftsführer`, `Gesellschafter`, `Vertreten durch`), avoiding disclaimer prose (`nicht verantwortlich`) and IBAN false positives, then cut `400` chars after the contiguous legal cluster and snap to line boundaries.
4. Verify the cut still retains the head anchor and at least one strong signal (falling back to keyword-context windows if needed), and log before/after character and token estimates.

## Tests

```bash
python -m pytest tests/ -v
```
