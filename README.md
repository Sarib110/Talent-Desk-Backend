<div align="center">

# TalentDesk API

**AI-assisted recruitment backend: CV extraction, local hiring, onboarding and an in-app recruitment assistant.**

![Python](https://img.shields.io/badge/Python-3.11-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-0.117-009688?logo=fastapi&logoColor=white)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-psycopg%203-4169E1?logo=postgresql&logoColor=white)
![Architecture](https://img.shields.io/badge/Architecture-Hexagonal-6E40C9)
![Cloud](https://img.shields.io/badge/Cloud-GCP%20%7C%20Azure-0A66C2)
![Tests](https://img.shields.io/badge/Tests-pytest-0A9EDC?logo=pytest&logoColor=white)

[Overview](#overview) · [Architecture](#architecture) · [Project structure](#project-structure) · [API](#api) · [Getting started](#getting-started) · [Configuration](#configuration) · [Testing](#testing) · [Deployment](#deployment)

</div>

---

## Overview

TalentDesk API powers the [TalentDesk web app](https://github.com/Sarib110/Talent-Desk-Frontend). It reads CVs and applicant documents, matches candidates against job requirements with LLMs, and keeps recruiters in control of every decision.

| Module | What it does |
| --- | --- |
| **CV extraction** | Upload a batch of CVs or a workbook, define positions, and get structured candidate profiles with scores and evidence. |
| **Local hiring** | Jobs and adverts synced from Oracle, applicants checked against job rules, document findings, screening and review decisions, and write-back to Oracle. |
| **Hiring team** | Role-based access: admins, screeners, reviewers and viewers scoped to adverts, jobs and applicants. |
| **Onboarding** | Candidate documents, AI readings and discrepancy resolution. |
| **Assistant** | A context-aware recruitment copilot and per-page chat that can read, explain and propose edits. |

## Architecture

The codebase follows **Hexagonal Architecture (Ports and Adapters)**. Business rules sit in the centre and know nothing about HTTP, databases or cloud vendors. Everything external is reached through a port and plugged in at startup.

```mermaid
flowchart TB
    HTTP["Inbound adapter: FastAPI routes, auth, access guard"]

    subgraph CORE["Application core"]
        APP["Application: use cases"]
        DOMAIN["Domain: pure rules and records"]
        PORTS["Ports: interfaces"]
    end

    subgraph OUT["Outbound adapters"]
        PG[("PostgreSQL")]
        STORE["Storage: GCS, Azure Blob, local"]
        LLM["LLM: Gemini, Azure OpenAI"]
        OCR["OCR: Document AI, Document Intelligence"]
        ORACLE["Oracle"]
        DOCS["Documents: PDF, Office, advert image"]
    end

    BOOT["bootstrap.wire()"]

    HTTP --> APP
    APP --> DOMAIN
    APP --> PORTS
    PORTS -.-> PG
    PORTS -.-> STORE
    PORTS -.-> LLM
    PORTS -.-> OCR
    PORTS -.-> ORACLE
    PORTS -.-> DOCS
    BOOT -. binds .-> PORTS

    classDef core fill:#EEF2FF,stroke:#6366F1,color:#1E1B4B
    classDef inbound fill:#ECFDF5,stroke:#10B981,color:#064E3B
    classDef outbound fill:#FFF7ED,stroke:#F97316,color:#7C2D12
    classDef boot fill:#F1F5F9,stroke:#64748B,color:#0F172A
    class APP,PORTS,DOMAIN core
    class HTTP inbound
    class PG,STORE,LLM,OCR,ORACLE,DOCS outbound
    class BOOT boot
```

### Dependency rule

Dependencies only point inwards. The rule is checked on every change.

```mermaid
flowchart TB
    A["adapters/inbound"] --> B["application"]
    C["adapters/outbound"] --> P["application/ports"]
    B --> P
    B --> D["domain"]
    P --> D
    C --> D
    BOOT["bootstrap"] --> C
    BOOT --> P

    classDef layer fill:#F8FAFC,stroke:#334155,color:#0F172A
    class A,B,C,P,D,BOOT layer
```

| Layer | Allowed to use | Never uses |
| --- | --- | --- |
| `domain` | Python standard library | application, adapters, FastAPI, psycopg, cloud SDKs |
| `application` | domain, ports | adapters, FastAPI, psycopg, cloud SDKs |
| `adapters/inbound` | application, ports, domain | outbound adapters |
| `adapters/outbound` | ports, domain | inbound adapters |
| `bootstrap` | everything | — |

### Request lifecycle

```mermaid
sequenceDiagram
    autonumber
    participant UI as TalentDesk web app
    participant R as FastAPI route
    participant G as Auth and team guard
    participant U as Use case
    participant P as Port
    participant A as Adapter

    UI->>R: HTTPS request with session cookie (or portal JWT)
    R->>G: Verify session and role
    G-->>R: AuthenticatedUser
    R->>U: Call use case
    U->>P: Ask for data or a service
    P->>A: Delegate to the bound adapter
    A-->>U: Result
    U-->>R: Domain result or application error
    R-->>UI: JSON response (400 / 403 / 404 mapped from errors)
```

### Ports and adapters

| Port | Responsibility | Adapters |
| --- | --- | --- |
| `persistence` | Jobs, applicants, batches, team, onboarding | PostgreSQL stores |
| `chat_store` | Assistant conversations, versions, proposals | PostgreSQL, in-memory |
| `storage` | Upload, download and sign files | Google Cloud Storage, Azure Blob, local disk |
| `llm` | Chat and structured generation | Vertex AI Gemini, Azure OpenAI |
| `ocr` | Text from scanned documents | Document AI, Azure Document Intelligence |
| `documents` | PDF reading, Office conversion, previews, advert image | PyMuPDF, LibreOffice, Playwright |
| `hr` | Oracle vacancies, lookups and decision write-back | BigQuery reader, Apigee write-back |
| `speech` | Speech to text for the assistant | Google Cloud Speech |
| `scanning` | Malware scan of uploads | Upload scan service |

The cloud is picked with one setting, `CLOUD_PROVIDER=gcp|azure`. No use case changes.

## Project structure

```text
talentdesk/
├── domain/                 Pure business rules and records, no I/O
│   ├── local_hiring/       Oracle contract, team rules, mapping, wording, filters
│   ├── file_types.py       File kind detection and preview rules
│   ├── experience.py       Experience calculation
│   └── workbook.py         Workbook parsing rules
├── application/            Use cases
│   ├── ports/              Interfaces to the outside world
│   ├── local_hiring/       Sync, decisions, team, findings
│   ├── assistant/          Copilot, applicant chat, page chat
│   ├── extraction.py       CV extraction pipeline
│   ├── general_hiring.py   Batches and positions
│   ├── onboarding.py       Onboarding candidates and documents
│   └── errors.py           InvalidRequest · Forbidden · NotFound
├── adapters/
│   ├── inbound/http/       Routes, auth, access guard, schemas, error mapping
│   └── outbound/           postgres · storage · llm · ocr · hr · documents · speech
├── bootstrap.py            Composition root: wire() binds every port
├── cloud.py                Cloud provider selection
└── config.py               Settings and defaults
main.py                     FastAPI application
tests/                      pytest suite
```

## API

All endpoints live under `/api` and need a signed-in person: a session cookie, or a JWT signed by the company portal. Interactive docs are at `/docs` when `SHOW_DOCS=true`.

| Area | Endpoints |
| --- | --- |
| Health | `GET /health` |
| Signing in | `/api/auth/session`, `/api/auth/sign-in`, `/api/auth/sign-out`, `/api/auth/set-password`, `/api/auth/change-password` |
| Dashboard | `/api/dashboard` |
| CV extraction | `/api/batches/...` |
| Jobs and adverts | `/api/jobs`, `/api/jobs/{job_id}`, `/api/jobs/{job_id}/announcement`, `/api/announcements/...` |
| Applicants | `/api/jobs/{job_id}/applicants/...` (documents, findings, decision, review, Oracle requests) |
| Oracle | `/api/oracle/status`, `/api/oracle/lookups`, `/api/oracle/sync` |
| Hiring team | `/api/team`, `/api/team/members`, `/api/team/scope`, `/api/batches/{id}/shares` |
| Onboarding | `/api/onboarding/candidates/...` |
| Assistant | `/api/chat`, `/api/talk/{scope}/{record_id}/...`, `/api/talk/speech-to-text` |

## Getting started

**Prerequisites:** Python 3.11, PostgreSQL 13+, LibreOffice (for Word to PDF), and credentials for GCP or Azure.

```bash
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
playwright install chromium
cp .env.example .env               # fill in the values
uvicorn main:app --port 8080
```

The API creates its tables on startup. Open `http://localhost:8080/health` to check it is up.

> On Windows, run the server in Docker or WSL. Async psycopg does not support the default Windows event loop.

## Configuration

Copy `.env.example` to `.env`. The main settings:

| Variable | Purpose |
| --- | --- |
| `APP_URL` | Address of the web app, for the links `talentdesk.invite` prints |
| `JWT_SECRET_KEY` | Secret the company portal signs user tokens with. Empty when TalentDesk runs on its own |
| `DATABASE_URL` | PostgreSQL connection string **(required)** |
| `CLOUD_PROVIDER` | `gcp` (default) or `azure` |
| `GCP_PROJECT`, `GCS_BUCKET`, `DOCUMENT_AI_*` | Google Cloud services |
| `AZURE_OPENAI_*`, `AZURE_STORAGE_*`, `AZURE_DOCUMENT_INTELLIGENCE_*` | Azure services |
| `USE_LOCAL_STORAGE`, `LOCAL_UPLOAD_DIR` | Store files on disk for local development |
| `TEAM_ACCESS` | Role-based access, **on by default** (`false` turns it off) |
| `TEAM_ADMINS`, `SUPER_USER_EMAILS` | Administrators; with `ENV=production` and access on, the app does not start without one |
| `CHAT_MODEL`, `PRO_MODEL` | Default LLM models |
| `HR_*` | Oracle data source and decision write-back |
| `PII_ENCRYPTION_KEYS`, `PII_INDEX_KEY` | Encrypt civil IDs and passport numbers at rest (first key encrypts, all decrypt) |
| `RETENTION_DAYS` | Daily purge of non-hired local data untouched this many days (`0` = off) |
| `TASK_WORKER_ENABLED`, `TASK_WORKER_CONCURRENCY` | Background task worker |
| `GEMINI_TIMEOUT_SECONDS`, `GEMINI_MAX_RETRIES` | Model call timeout and retries |
| `CORS_ORIGINS`, `SHOW_DOCS`, `PORT`, `WORKERS` | Server settings |

### Signing in

There are no default accounts. Put the first admin's email in `TEAM_ADMINS`, then make them a one-time link:

```bash
python -m talentdesk.invite admin@example.com
```

They open it and choose a password. Everyone else is added on the Team page, which gives the admin a link to send.
The same button resets a forgotten password.

- Passwords are hashed with scrypt. Five wrong tries lock the email for 15 minutes.
- Sessions live in the database behind an HTTP-only, `SameSite=Lax` cookie: 12 hours, or 14 days with "Keep me signed
  in". Signing out, changing the password or removing the person from the team ends them at once.
- Invitations last 7 days and resets 24 hours, work once, and only their hash is stored.
- With `ENV=production` the cookie is sent over HTTPS only, and `CORS_ORIGINS` must name the web app (not `*`) when it
  runs on another origin.

### Access

| Role | Can do |
| --- | --- |
| Admin | Everything, including creating and deleting jobs, managing the team and reading the audit trail |
| Screener | Works on assigned applicants and sends the first verdict |
| Reviewer | Works on assigned applicants and approves verdicts or sends them back, never their own |
| Viewer | Reads what they are assigned and changes nothing |

- A role on an advert covers its jobs and applicants. The nearest level wins, role by role.
- CV batches belong to whoever created them. The owner or an admin shares a batch with teammates as `editor` or
  `viewer`. Batches from before owners were recorded are visible to admins only until they share them.
- Every route is classified in `application/access_policy.py`. An unclassified route is admin only, and
  `tests/test_access.py` fails if one is missing.

### Trust and operations

- **AI match score.** Always counted from the evaluated requirements (`domain/scoring.py`), never taken from the
  model's own number. Each applicant stores `aiProvenance`: source (`llm`, `oracle_rules` or `manual`), model, prompt,
  prompt version (a hash of the prompt text) and scoring version.
- **Eval set.** `python evals/run_eval.py` checks the applicant AI against labelled cases in `evals/cases/` and fails
  below `--min-accuracy` or above `--max-false-passes`. Keep real CVs in `evals/cases/private/` (git-ignored). Run it
  before changing a prompt or a model.
- **Audit trail.** Every change through `/api` goes to the append-only `audit_log` table (a trigger refuses updates
  and deletes), with before/after values for deletes, edits, approvals, findings, onboarding and team changes. IDs are
  masked. Admins read it at `GET /api/audit`.
- **Personal data.** With `PII_ENCRYPTION_KEYS` set, civil IDs and passport numbers are encrypted at rest and existing
  rows are encrypted at startup. Civil-ID search matches the full number. Set `PII_INDEX_KEY` before rotating keys.
- **Background work.** CV reads, requirement rechecks and the retention purge run from a Postgres queue (`task_queue`)
  with retries, backoff and leases, so they survive restarts and run safely on several workers.

## Testing

```bash
pytest -q
```

Tests run without a database or cloud account. Ports are bound to in-memory fakes in `tests/conftest.py`.

To also run the Postgres integration tests, point `TALENTDESK_TEST_DATABASE_URL` at a throwaway database (its
`public` schema is dropped):

```bash
docker run -d --rm --name talentdesk-test-pg -e POSTGRES_PASSWORD=test -e POSTGRES_DB=talentdesk -p 55432:5432 postgres:16-alpine
TALENTDESK_TEST_DATABASE_URL=postgresql://postgres:test@localhost:55432/talentdesk pytest -q
```

## Deployment

```bash
docker build -t talentdesk-api .
docker run -p 8080:8080 --env-file .env talentdesk-api
```

The image is based on `python:3.11-slim` and includes LibreOffice, Arabic and Latin fonts, and headless Chromium. `requirements.txt` pins the exact tested versions; `pyproject.toml` lists the direct dependencies.

## Related

- [Talent-Desk-Frontend](https://github.com/Sarib110/Talent-Desk-Frontend): the Angular web app.
