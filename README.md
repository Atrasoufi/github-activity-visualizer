# GitHub Activity Visualizer API

A resilient, production-oriented backend service built with **Django 6.1**, **Django REST Framework**, **PostgreSQL**, and **Docker** that fetches, caches, and serves GitHub user contribution calendar statistics via the GitHub GraphQL API.

Designed with fault tolerance in mind, this service protects downstream clients from GitHub API rate limits, network timeouts, and upstream outages using a dual-layer caching strategy (**Fresh + Stale Cache Fallback**) and structured domain exception handling.

---

## Key Features

- **GitHub GraphQL Integration:** Fetches structured daily contribution data (`contributionCalendar`) for any GitHub user.
- **Dual-Layer Cache Resilience (Stale-While-Error):**
  - Stores both a **fresh cache** (`TTL: 300s`) and a **stale backup cache** (`TTL: 86400s`).
  - Automatically falls back to serving stale cached data (`200 OK`) when GitHub is unreachable, times out, returns `5xx`, or triggers rate limits (`403` / `429`).
- **Hardened HTTP Client:**
  - Enforces explicit `(connect, read)` timeouts `(3.05s, 10s)`.
  - Handles HTTP `403` (`X-RateLimit-Remaining: 0`), `429 Too Many Requests`, and GraphQL `RATE_LIMITED` errors, propagating `Retry-After` headers cleanly.
  - Maps upstream network/server failures to structured `503 Service Unavailable` and `429 Too Many Requests` responses instead of unhandled `500` errors.
- **Interactive API Documentation:** Auto-generated OpenAPI schema with **Swagger UI** and **ReDoc**.
- **Comprehensive Mocked Test Suite:** 31 isolated unit and integration tests covering cache hits/misses, stale fallbacks, rate limits, timeouts, and security (ensuring tokens are never leaked in logs).

---

## Tech Stack

- **Backend:** Python 3.14, Django 6.1, Django REST Framework
- **Database & Caching:** PostgreSQL, Django Cache Framework (configurable for Redis/Memcached in production)
- **Containerization:** Docker & Docker Compose
- **Code Quality & Testing:** Ruff (linter & formatter), Django `TestCase` / `APITestCase`, `unittest.mock`

---

## Project Structure

```text
github-activity-visualizer/
├── config/                 # Django project settings, URLs, ASGI/WSGI
├── contributions/          # Core app: GitHub client, caching, exceptions, views, tests
│   ├── services.py         # Hardened GitHub GraphQL client & fresh/stale cache logic
│   ├── exceptions.py       # Custom domain exceptions with retry/status metadata
│   ├── views.py            # DRF API endpoints & graceful error responses
│   ├── serializers.py      # Request/response validation and serialization
│   └── tests.py            # 31 mocked unit & API resilience tests
├── docker-compose.yml      # Multi-container setup (Django + PostgreSQL)
├── Dockerfile              # Application container definition
├── pyproject.toml          # Ruff linting & formatting rules
└── manage.py

```

---

## Getting Started

### 1. Clone & Configure Environment

```bash
git clone [https://github.com/Atrasoufi/github-activity-visualizer.git](https://github.com/Atrasoufi/github-activity-visualizer.git)
cd github-activity-visualizer
cp .env.example .env

```

Update `.env` with your GitHub Personal Access Token (`GITHUB_TOKEN`) and desired cache/timeout parameters:

```env
GITHUB_TOKEN=ghp_your_personal_access_token
GITHUB_API_TIMEOUT_CONNECT=3.05
GITHUB_API_TIMEOUT_READ=10
GITHUB_CACHE_TTL=300
GITHUB_STALE_CACHE_TTL=86400

```

### 2. Run with Docker (Recommended)

```bash
docker compose up -d --build

```

The API will be available at `http://127.0.0.1:8000`.

### 3. Run Locally (Without Docker)

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python manage.py migrate
python manage.py runserver

```

---

## API Endpoints & Documentation

Once the server is running, explore and test endpoints interactively:

* **Swagger UI:** `http://127.0.0.1:8000/api/docs/`
* **ReDoc:** `http://127.0.0.1:8000/api/redoc/`
* **OpenAPI Schema:** `http://127.0.0.1:8000/api/schema/`

### Example Request

```bash
curl -i [http://127.0.0.1:8000/api/v1/contributions/octocat/](http://127.0.0.1:8000/api/v1/contributions/octocat/)

```

---

## Running Tests & Linting

All tests are completely isolated using mocks and make zero real network calls to GitHub.

### Using Docker

```bash
docker compose up -d db
docker compose run --rm web python manage.py test

```

### Locally

```bash
python manage.py test
ruff check .
ruff format --check .

```

---

## Architectural Highlights for Production

* **Graceful Degradation:** Cache read/write errors are caught and logged without breaking incoming user requests.
* **Log Hygiene:** Warning logs record only the target username and exception class—sensitive tokens (`GITHUB_TOKEN`) are never written to logs.
* **Scalable Caching:** Uses `LocMemCache` out of the box for local development, and supports switching to a shared **Redis** backend via environment variables (`CACHE_BACKEND`, `CACHE_LOCATION`) for multi-worker deployments.
