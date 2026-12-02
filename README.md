# CardataScraper

**_(Human-written document — please read carefully)_**

**Short Description:**
Data scraper that extracts car sale posts from Facebook, stores them in PostgreSQL, and tracks scraping metrics.

> **Jump to:** [Quick Start](#quick-start) · [Architecture](#architecture) · [Flow](#flow) · [Technical docs](docs/TECHNICAL.md)

## Architecture

### Frontend
- [_See repo_](https://github.com/CamasSaul/cardata-dashboard)
- **Dashboard** for analysis:
  - Framework: [Tremor](https://www.tremor.so/) (React).
  - Deployed with [Vercel](https://vercel.com).


### Cloud
- **Postgres** Database:
  - Serverless database on the [Neon](https://neon.com/) platform.
  - Free tier up to 1GB storage.


### Backend (Containers)
1. **Scraper** Worker (TypeScript, Playwright)
2. **Orchestrator** (Python)
3. **Database** (local PostgreSQL)
4. **Processor** Worker (Python)
5. **Ollama** API (qwen3:8b)
6. **Normalizer** Worker (Python)


## Flow
1. API receives a scrape request → orchestrator reads sources from PostgreSQL.
2. Orchestrator enqueues tasks in Redis (`scrape_tasks`).
3. Worker consumes task, scrapes via Playwright, publishes result in Redis (`scrape_results`).
4. Orchestrator receives result, inserts posts into `raw_posts`, writes metrics to `metrics_scraper`.
5. Orchestrator queues new posts in worker-sized batches, marking them `pending` before publishing to Redis (`process_tasks`).
6. Processor Worker extracts car data from post text via Ollama model (qwen3:8b).
7. Processor saves raw extraction to `raw_car_data` table in local PostgreSQL.
8. Normalizer Worker applies local rules and skips the ones that cannot be confidently normalized.
9. Normalizer publishes normalized results to Redis (`process_results`).
10. Orchestrator upserts normalized car data to Neon cloud and updates post status.

**Normalization Pipeline:**
The normalizer cleans extracted fields and applies aliases, catalog matching, and validation locally. Make and model candidates come from `orchestrator/normalization_data/models_catalog.json`; canonical values for `fuel_type`, `body_type`, `transmission`, `trim`, `color`, and `location` come from `orchestrator/normalization_data/general_normalization.json` and take precedence over database rules; these fields are normalized locally. Text fields are published in lowercase ASCII `snake_case`; unknown trims and locations are retained in that format because neither has a complete global catalog. Records are skipped only when make/model remain uncertain or required data is missing.

## Quick Start

### Prerequisites

- **Docker** and **Docker Compose** (required for the full stack)

### Start everything

Docker Compose builds and starts all 6 services: Redis, PostgreSQL, Orchestrator + API, Scraper Worker, Processor Worker, and Normalizer Worker.

```bash
docker compose up --build -d
```

The API is available at `http://localhost:8000` with interactive docs at `http://localhost:8000/docs`.

### Follow logs

```bash
docker compose logs -f
```

### Stop everything

```bash
docker compose down
```

### Scaling Workers

To run multiple scraper workers in parallel:

```bash
# Start 3 workers instead of 1
docker compose up --scale scraper-worker=3 --build -d
```

## Documentation

Interested in seeing how it works in depth? Read the technical documentation in
**[docs/TECHNICAL.md](docs/TECHNICAL.md)**:

- [API Endpoints](docs/TECHNICAL.md#api-endpoints)
- [Configuration](docs/TECHNICAL.md#configuration) (`config/settings.yaml` and env vars)
- [Auto-Cycling Sources](docs/TECHNICAL.md#auto-cycling-sources)
- [Database Schema](docs/TECHNICAL.md#database-schema)
- [Project Structure](docs/TECHNICAL.md#project-structure)
- [Adding a New Scraper Driver](docs/TECHNICAL.md#adding-a-new-scraper-driver)
- [Authentication](docs/TECHNICAL.md#authentication) (Facebook credentials and cookies)
- [Data Processing with Ollama](docs/TECHNICAL.md#data-processing-with-ollama)
- [Kev Normalization Pipeline](docs/TECHNICAL.md#kev-normalization-pipeline)
- [Cloud Dashboard (Neon + Render)](docs/TECHNICAL.md#cloud-dashboard-neon--render)
- [Known Limitations](docs/TECHNICAL.md#known-limitations)
