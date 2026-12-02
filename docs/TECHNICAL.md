# CardataScraper — Technical Documentation

Detailed reference for setup, configuration, data model, and the internal pipelines.
For a project overview and the quick start, see the [README](../README.md).

## Table of Contents

- [API Endpoints](#api-endpoints)
- [Configuration](#configuration)
- [Auto-Cycling Sources](#auto-cycling-sources)
- [Database Schema](#database-schema)
- [Project Structure](#project-structure)
- [Adding a New Scraper Driver](#adding-a-new-scraper-driver)
- [Authentication](#authentication)
- [Data Processing with Ollama](#data-processing-with-ollama)
- [Kev Normalization Pipeline](#kev-normalization-pipeline)
- [Cloud Dashboard (Neon + Render)](#cloud-dashboard-neon--render)
- [Known Limitations](#known-limitations)

## API Endpoints

Once the API is running, visit `http://localhost:8000/docs` for interactive documentation.

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/sources` | List all data sources |
| POST | `/sources` | Add a new source |
| GET | `/sources/{id}` | Get source details |
| PUT | `/sources/{id}` | Update source (status, interval) |
| DELETE | `/sources/{id}` | Delete source |
| GET | `/sources/{id}/posts` | Get posts from a source |
| POST | `/sources/{id}/scrape` | Trigger scrape for one source |
| POST | `/sources/scrape-all` | Trigger scrape for all active sources |
| POST | `/sources/scrape-next` | Cycle next source (least recently scraped first) |
| GET | `/metrics` | Get scraping metrics |
| GET | `/health` | Health check |

### Example: Trigger a scrape

```bash
# Scrape all active sources
curl -X POST http://localhost:8000/sources/scrape-all

# Scrape a specific source
curl -X POST http://localhost:8000/sources/1/scrape

# Auto-cycle the least recently scraped source
curl -X POST http://localhost:8000/sources/scrape-next

# Check metrics
curl http://localhost:8000/metrics
```

## Configuration

All settings are in `config/settings.yaml`:

```yaml
redis:
  host: localhost
  port: 6379

postgres:
  host: localhost
  port: 5432
  database: cardata
  user: cardata_user
  password: cardata_password

playwright:
  headless: true
  timeout: 30000

scraper:
  max_retries: 3
  concurrent_workers: 3

orchestrator:
  auto_cycle_enabled: true
  auto_cycle_interval: 300  # seconds between cycles
  auto_cycle_batch_size: 1  # sources per cycle
```

You can override via environment variables:
- `REDIS_HOST`, `REDIS_PORT`
- `POSTGRES_HOST`, `POSTGRES_PORT`, `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD`
- `NEON_HOST`, `NEON_PORT`, `NEON_DB`, `NEON_USER`, `NEON_PASSWORD` (for cloud dashboard)
- `OLLAMA_HOST`, `OLLAMA_PORT`, `OLLAMA_MODEL` (for data processing)

See `.env.example` for all available variables.

## Auto-Cycling Sources

The orchestrator automatically cycles through active sources, prioritizing the **least recently scraped** ones. No manual trigger is needed — once the orchestrator starts, it will continuously scrape all registered sources in rotation.

**How it works:**
1. Every `auto_cycle_interval` seconds (default: 300s / 5 minutes), the orchestrator checks all active sources.
2. It picks the `auto_cycle_batch_size` sources that were scraped longest ago (or never scraped).
3. Those sources are enqueued for scraping immediately.
4. There is **no 24-hour cooldown** — the same URL can be scraped repeatedly.

**Configuration:**
- Set `auto_cycle_enabled: false` to disable auto-cycling.
- Adjust `auto_cycle_interval` to control how often new tasks are submitted.
- Increase `auto_cycle_batch_size` to submit multiple sources per cycle.

You can also trigger manual cycles via the API:
```bash
# Cycle the next source (least recently scraped)
curl -X POST http://localhost:8000/sources/scrape-next

# Cycle the next 3 sources
curl -X POST "http://localhost:8000/sources/scrape-next?count=3"
```

## Database Schema

### `web_sources`
Data sources (Facebook groups). Contains URL, title, status, scrape interval, and last scraped timestamp.

### `raw_posts`
Extracted posts with deduplication by hash. Each post has source reference, raw text, hash, and process status. `processed` means Ollama's extraction was persisted as a related `raw_car_data` row; later Kev normalization or Neon upsert outcomes do not change this status. Posts without a persisted extraction are marked `invalid` or `error` as appropriate.

### `metrics_scraper`
One row per worker per task. Tracks the entire scrape process:
- Worker metrics: scraping time, posts count, invalid posts count
- DB metrics: insert time, new rows, duplicated rows
- Process status: success, partial, or failed

### `metrics_processor`
One row per processor batch, tracking queued, processed, failed, and no-car post counts, plus processing time.

### `cars` (in Neon cloud only)
Normalized listings are stored only in Neon (`db/cars_neon.sql`). Each row has a unique `id_raw_car_data` that identifies its local extraction, plus vehicle fields including `body_type` and `created_at`. The local and Neon databases are separate, so `id_raw_car_data` is an application-level reference rather than a PostgreSQL foreign key.

### `raw_car_data`
Local queue of Ollama extraction results for Kev normalization. Rows contain `id_raw_car_data`, `id_raw_post`, `ollama_json`, `status` (`pending`, `normalized`, `failed`, `skipped`, `invalid`), `created_at`, `process_at`, and `skipped_reason`. Source URL and raw post text are obtained through the `id_raw_post` relationship.

### `field_validations`
Stores fallback normalization candidates and rules in JSONB. `valid` lists define canonical values, `aliases` maps input variants to canonical values, and `candidates` maps canonical values to descriptions for fuzzy matching and Kev. Values from `general_normalization.json` override database rules for its fields; make/model values come from the separate JSON catalog. For example: `{"valid":["sedan","suv"],"aliases":{"sport utility vehicle":"suv"},"candidates":{"sedan":"Passenger car with a separate trunk"}}`.

Normalization cleans whitespace and comparison keys, applies exact canonical/alias matching, then fuzzy matching. High-confidence fuzzy matches are accepted; remaining candidates and their descriptions are sent to Kev together with the original raw post text. Uncertain matches are marked `skipped`; missing `model` or `year` is `invalid`; missing `price` is `skipped` with a reason.

### Creating the schema

`db/init.sql` contains the complete local schema and seed data. It runs automatically the first time the PostgreSQL volume is initialized (it is mounted in `docker-compose.yml`). `db/cars_neon.sql` creates the cloud `cars` table in Neon.

To recreate the local tables from scratch, remove the volume and start the stack again:

```bash
docker compose down -v
docker compose up --build -d
```

`down -v` also deletes scraped posts and metrics, so back them up first if needed.

## Project Structure

```
cardatascraper/
├── README.md                  # Project overview and quick start
├── docs/
│   └── TECHNICAL.md           # This document: setup, schema, pipelines
├── config/
│   └── settings.yaml          # Centralized configuration
├── db/
│   ├── init.sql               # Complete local schema + seed data (sources, posts, queues, validations, metrics)
│   └── cars_neon.sql          # Processed cars table (Neon cloud)
├── docker-compose.yml         # Redis, PostgreSQL, API/orchestrator, scraper, processor, normalizer, and Ollama
├── .dockerignore              # Docker build exclusions
├── .env.example               # Environment variables template (local + Neon)
├── requirements-dashboard.txt # Dashboard dependencies for Render
├── dashboard/                 # Public dashboard (FastAPI + HTML)
│   ├── app.py                 # FastAPI app connected to Neon
│   ├── templates/             # Jinja2 HTML templates
│   └── static/                # CSS styles
├── orchestrator/
│   ├── Dockerfile             # Orchestrator + API + Processor container
│   ├── api.py                 # FastAPI REST service
│   ├── cloud_db.py            # Neon cloud DB connection and car operations
│   ├── db.py                  # PostgreSQL connection pool and helpers (including field_validations)
│   ├── jev_client.py          # Kev client for candidate selection
│   ├── model_catalog.py       # JSON make/model catalog loader
│   ├── normalization.py       # Cleanup, alias matching, and fuzzy matching
│   ├── normalization_data/
│   │   ├── general_normalization.json # Canonical values for other vehicle fields
│   │   └── models_catalog.json # Canonical makes and their models
│   ├── normalizer.py          # Normalizer worker (Kev normalization pipeline)
│   ├── ollama_client.py       # Ollama API client for car data extraction
│   ├── orchestrator.py        # Task distribution, result processing, car upsert
│   ├── processor.py           # Processor worker (Ollama extraction)
│   ├── task_manager.py        # Redis task state management
│   └── requirements.txt       # Python dependencies
├── scraper/
│   ├── Dockerfile             # Scraper worker container (Playwright + Firefox)
│   ├── secrets/
│   │   └── credentials.json.example  # Credentials template
│   ├── src/
│   │   ├── auto-auth.ts       # Automatic login and session management
│   │   ├── cookie-manager.ts  # Facebook session cookie management
│   │   ├── driver.ts          # ScraperDriver interface
│   │   ├── facebook-driver.ts # Facebook-specific scraping logic
│   │   ├── hash-utils.ts      # SHA-256 hashing + text similarity
│   │   ├── scraper.ts         # Generic scraper (Playwright lifecycle)
│   │   └── worker.ts          # Redis worker (consumes tasks, publishes results)
│   ├── package.json
│   └── tsconfig.json
└── .gitignore
```

## Adding a New Scraper Driver

To scrape a new website (e.g., Mercado Libre):

1. Create `scraper/src/mercadolibre-driver.ts` implementing `ScraperDriver`:
   ```typescript
   import { ScraperDriver, ScrapePost, ScrapedData, DriverOptions } from './driver';

   export class MercadoLibreDriver implements ScraperDriver {
     async preparePage(page: any, options: DriverOptions): Promise<void> { /* ... */ }
     extractRawPosts(page: any): ScrapePost[] { /* ... */ }
   }
   ```

2. Update `worker.ts` to use the new driver for matching URLs.

## Authentication

Facebook requires authentication to access group content. The scraper uses an automatic login mechanism based on credentials stored in `secrets/credentials.json`.

### Setting up authentication

1. Copy the credentials template:
   ```bash
   cp scraper/secrets/credentials.json.example scraper/secrets/credentials.json
   ```

2. Edit `scraper/secrets/credentials.json` with your real Facebook email and password:
   ```json
   {
     "user": "your-facebook-email@example.com",
     "password": "your-facebook-password"
   }
   ```

3. The scraper worker will automatically detect missing/expired cookies and perform auto-login on startup. No manual login step is needed.

### Refreshing cookies

If cookies expire, simply delete the stored session file and restart the worker:
```bash
rm scraper/secrets/storage-state.json
docker compose up --build -d scraper-worker
```

The worker will detect the missing session, perform auto-login with the credentials, and save new cookies automatically.

With Docker, the `secrets/` directory is mounted into the worker container, so cookies saved inside the container are available locally.

### Project Structure (secrets)

```
secrets/
├── credentials.json.example   # Template (committed to git)
├── credentials.json           # Your real credentials (gitignored)
└── storage-state.json         # Generated cookies (gitignored)
```

## Data Processing with Ollama

The system uses **Ollama** (local AI) to extract structured car data from raw post text.

### Setting up Ollama

1. Install Ollama from [ollama.ai](https://ollama.ai).
2. Pull a model for extraction:

```bash
# Recommended model for Spanish text extraction
ollama pull qwen3:8b

# Alternative models
ollama pull llama3.2:3b    # Faster, lighter
ollama pull qwen2.5:7b     # Good balance
```

3. Start the Ollama server:

```bash
ollama serve
```

4. Configure the environment variables:

```bash
OLLAMA_HOST=localhost
OLLAMA_PORT=11434
OLLAMA_MODEL=qwen3:8b
```

### How it works

The Processor Worker consumes raw posts from Redis, sends the post text to Ollama with an extraction prompt, and receives a JSON with car data (make, model, trim, body type, year, price, mileage, fuel type, transmission, color, location, description).

## Kev Normalization Pipeline

After Ollama extracts raw car data, the **Normalizer Worker** validates and normalizes each field using the **Kev** decision model (`kev:0.8b-q8_0`) via Ollama.

### Setting up the Kev model

1. Pull the Kev model from Ollama:

```bash
ollama pull kev:0.8b-q8_0
```

2. Verify the model is available:

```bash
ollama list | grep kev
```

You should see `kev:0.8b-q8_0` in the output. If not, re-run the pull command.

3. Start the Ollama server (if not already running):

```bash
ollama serve
```

### How normalization works

The normalization pipeline has three stages:

1. **Pre-validation**: Before sending to Kev, the normalizer validates types and ranges:
   - `year`: must be an integer between 1900 and next calendar year
   - `price`: must be a positive number
   - `mileage`: must be a non-negative number
   Invalid values are cleared (set to `null`) before Kev processing.

2. **Deterministic matching and Kev normalization**:
   - Clean whitespace and compare accent/punctuation-insensitive alphanumeric keys.
   - Match canonical values and aliases exactly; auto-accept fuzzy matches at high confidence.
   - Send the top fuzzy candidates, their descriptions, and the original post text to Kev for ambiguous choices.
   - If Kev cannot make a confident choice, mark the row `skipped` with a reason; do not publish raw extraction data as normalized.

3. **Post-validation**: After Kev returns normalized values, the normalizer checks against the `field_validations` table:
   - If a normalized value is not in the valid list, it is set to `"No especificado"`
   - For `color` and `location`, flexible validation keeps the value if it doesn't match exactly

### Defining valid values

Valid values are stored in the `field_validations` table. You can add or update them via SQL:

```sql
-- Add valid values for a field
INSERT INTO field_validations (field_name, validation_rules)
VALUES ('make', '{"valid": ["Toyota", "Honda"], "aliases": {"toyta": "Toyota"}, "candidates": {"Toyota": "Toyota passenger vehicles", "Honda": "Honda passenger vehicles"}}')
ON CONFLICT (field_name) DO UPDATE SET validation_rules = EXCLUDED.validation_rules;
```

Or via the Python API:

```python
from orchestrator import db

db.insert_field_validation('transmission', {
    'valid': ['Automática', 'Manual', 'CVT', 'No especificado'],
    'invalid': []
})
```

The normalizer reloads validation rules on startup. Restart the normalizer worker after updating the table.

### Running the Normalizer Worker

**With Docker Compose:**
```bash
docker compose up --build -d normalizer
```

**Standalone (local dev):**
```bash
cd orchestrator
python normalizer.py --config ../config/settings.yaml
```

### Result statuses

Rows missing `model` or `year` are marked `invalid`. Rows missing only `price` are marked `skipped`; ambiguous matches and non-car posts are also skipped with a `skipped_reason`. `process_at` records the latest completed processing attempt.

### Running the Processor Worker

**With Docker Compose:**
```bash
docker compose up --build -d processor
```

Set `PROCESSOR_WORKERS` to scale the processor replicas; the orchestrator uses the same value to control queueing:

```bash
PROCESSOR_WORKERS=3 docker compose up --build -d orchestrator processor
```

Each batch contains one task per processor worker. The maximum number of processor tasks in Redis is `2 * PROCESSOR_WORKERS - 1`; the count includes both queued tasks in `process_tasks` and executing tasks in `process_active_tasks`. A worker atomically moves a task into the active list, so it remains counted while running. When the combined count falls to `PROCESSOR_WORKERS - 1`, the orchestrator reserves and enqueues the next batch in ascending `id_raw_post` order. `POST /process/batch` uses this same limit and cannot override the configured batch size. Normalization results do not count against processor capacity.

**Standalone (local dev):**
```bash
cd orchestrator
python processor.py --config ../config/settings.yaml
```

### Changing the Ollama Model

Edit `config/settings.yaml` or set the `OLLAMA_MODEL` environment variable:

```yaml
ollama:
  model: "llama3.2:3b"  # or any model you've pulled
```

## Cloud Dashboard (Neon + Render)

The dashboard displays processed car data stored in **Neon** (serverless PostgreSQL) and can be deployed publicly on **Render**.

### Architecture

```
Scraper → raw_posts (local PG) → Processor → Ollama → raw_car_data (local PG)
                                                   ↓
                           Kev normalizer → Redis → Orchestrator → Neon (cloud PG)
                                                                    ↑
                                                             Render (Dashboard)
```

- **Your PC** runs scraping and processing. Operational tables (`web_sources`, `raw_posts`, `metrics_scraper`) stay in local PostgreSQL (Docker).
- The Processor Worker extracts car data via Ollama; the normalizer cleans and matches it before the Orchestrator sends accepted listings to **Neon**.
- **Render** deploys the dashboard (FastAPI with HTML templates) that reads from Neon and is publicly accessible.

### Setting up Neon

1. Create a free account at [neon.tech](https://neon.tech) and create a new project.
2. Get your connection details from the Neon dashboard (host, database, user, password).
3. Apply the schema to your Neon database:

```bash
# Replace with your Neon connection string
psql "postgresql://user:password@host:5432/dbname?sslmode=require" -f db/cars_neon.sql
```

The script uses `CREATE TABLE IF NOT EXISTS`, so it is safe to rerun. If you are upgrading from the legacy `cars` schema, drop the old table first (`DROP TABLE cars;`) because its rows are invalid.

4. Configure the environment variables in `.env` or your system:

```bash
NEON_HOST=ep-your-project.us-east-1.aws.neon.tech
NEON_PORT=5432
NEON_DB=cardata
NEON_USER=your_user
NEON_PASSWORD=your_password
```

5. Verify the connection from your PC:

```bash
psql "postgresql://$NEON_USER:$NEON_PASSWORD@$NEON_HOST:$NEON_PORT/$NEON_DB?sslmode=require" -c "SELECT COUNT(*) FROM cars;"
```

### Deploying to Render

1. Push your code to a GitHub repository.

2. Go to [render.com](https://render.com) and create a free account.

3. Create a new **Web Service**:
   - Connect your GitHub repository
   - **Build Command**: `pip install -r requirements-dashboard.txt`
   - **Start Command**: `uvicorn dashboard.app:app --host 0.0.0.0 --port $PORT`
   - **Environment**: Python 3.11+

4. Add the following environment variables in Render's dashboard:
   - `NEON_HOST` - Your Neon database host
   - `NEON_PORT` - Port (default: 5432)
   - `NEON_DB` - Database name
   - `NEON_USER` - Database user
   - `NEON_PASSWORD` - Database password

5. Deploy and access your dashboard at the provided URL (e.g., `https://cardata-dashboard.onrender.com`).

### Dashboard Endpoints

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/` | Dashboard home with summary statistics |
| GET | `/cars` | List cars with filters (make, model, body type, year, price) |
| GET | `/stats` | Statistics: cars by make, year, fuel type |
| GET | `/health` | Health check endpoint |

### Running the Dashboard Locally

```bash
# Set environment variables
export NEON_HOST=ep-your-project.us-east-1.aws.neon.tech
export NEON_DB=cardata
export NEON_USER=your_user
export NEON_PASSWORD=your_password

# Install dependencies
pip install -r requirements-dashboard.txt

# Start the dashboard
python -m dashboard.app
# or
cd dashboard && python app.py
```

The dashboard will be available at `http://localhost:10000`.

### Project Structure (Dashboard)

```
dashboard/
├── __init__.py
├── app.py                 # FastAPI app connected to Neon
├── templates/
│   ├── base.html          # Base layout template
│   ├── index.html         # Dashboard home page
│   ├── cars.html          # Cars list with filters
│   └── stats.html         # Statistics page
└── static/
    └── style.css          # Responsive CSS styles
```

## Known Limitations

- **Facebook login mechanism**: The auto-login uses the "Create new account" form trick from the legacy scraper. If Facebook changes its login flow, the script may need updating.
- **No Docker in this environment**: Manual instructions are provided as a fallback when Docker is unavailable.
- **No API authentication**: The API has no auth layer — intended for personal/local use.
- **No dashboard authentication**: The public dashboard has no auth layer — intended for viewing scraped data only.
- **Ollama must be running locally**: The Processor Worker requires Ollama to be running on your machine. Docker Compose uses `host.docker.internal` to reach it.
- **Kev model must be pulled**: For normalization, run `ollama pull kev:0.8b`. If unavailable, the normalizer falls back to passing raw data directly. See the [Kev Normalization Pipeline](#kev-normalization-pipeline) section for details.
