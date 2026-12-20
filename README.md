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
| **Hiring team** | Role-based access: admins, screeners and reviewers scoped to jobs and adverts. |
| **Onboarding** | Candidate documents, AI readings and discrepancy resolution. |
| **Assistant** | A context-aware recruitment copilot and per-page chat that can read, explain and propose edits. |

## Architecture

The codebase follows **Hexagonal Architecture (Ports and Adapters)**. Business rules sit in the centre and know nothing about HTTP, databases or cloud vendors. Everything external is reached through a port and plugged in at startup.

```mermaid
flowchart LR
    subgraph IN["Inbound adapters"]
        HTTP["FastAPI routes<br/>auth · access guard · schemas"]
    end

    subgraph CORE["Application core"]
        direction TB
        APP["Application<br/>use cases"]
        PORTS{{"Ports<br/>interfaces"}}
        DOMAIN["Domain<br/>pure rules and records"]
        APP --> DOMAIN
        APP --> PORTS
    end

    subgraph OUT["Outbound adapters"]
        direction TB
        PG[("PostgreSQL")]
        STORE["File storage<br/>GCS · Azure Blob · local"]
        LLM["LLMs<br/>Gemini · Azure OpenAI"]
        OCR["OCR<br/>Document AI · Document Intelligence"]
        ORACLE["Oracle / KOC<br/>read and write-back"]
        DOCS["Documents<br/>PDF · Office · advert image"]
        MISC["Speech · malware scan"]
    end

    HTTP --> APP
    PORTS -. implemented by .-> PG
    PORTS -. implemented by .-> STORE
    PORTS -. implemented by .-> LLM
    PORTS -. implemented by .-> OCR
    PORTS -. implemented by .-> ORACLE
    PORTS -. implemented by .-> DOCS
    PORTS -. implemented by .-> MISC

    BOOT["bootstrap.wire()"] -. binds adapters to ports .-> PORTS

    classDef core fill:#EEF2FF,stroke:#6366F1,color:#1E1B4B
    classDef inbound fill:#ECFDF5,stroke:#10B981,color:#064E3B
    classDef outbound fill:#FFF7ED,stroke:#F97316,color:#7C2D12
    classDef boot fill:#F1F5F9,stroke:#64748B,color:#0F172A
    class APP,PORTS,DOMAIN core
    class HTTP inbound
    class PG,STORE,LLM,OCR,ORACLE,DOCS,MISC outbound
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

    UI->>R: HTTPS request with portal JWT
    R->>G: Verify token and role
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
| `koc` | Oracle vacancies, lookups and decision write-back | BigQuery reader, Apigee write-back |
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
│   └── outbound/           postgres · storage · llm · ocr · koc · documents · speech
├── bootstrap.py            Composition root: wire() binds every port
├── cloud.py                Cloud provider selection
└── config.py               Settings and defaults
main.py                     FastAPI application
tests/                      pytest suite
```

## API

All endpoints live under `/api` and need a portal-signed JWT. Interactive docs are at `/docs` when `SHOW_DOCS=true`.

| Area | Endpoints |
| --- | --- |
| Health | `GET /health` |
| Dashboard | `/api/dashboard` |
| CV extraction | `/api/batches/...` |
| Jobs and adverts | `/api/jobs`, `/api/jobs/{job_id}`, `/api/jobs/{job_id}/announcement`, `/api/announcements/...` |
| Applicants | `/api/jobs/{job_id}/applicants/...` (documents, findings, decision, review, Oracle requests) |
| Oracle | `/api/oracle/status`, `/api/oracle/lookups`, `/api/oracle/sync` |
| Hiring team | `/api/team`, `/api/team/members`, `/api/team/scope` |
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
| `JWT_SECRET_KEY` | Secret the portal signs user tokens with **(required)** |
| `DATABASE_URL` | PostgreSQL connection string **(required)** |
| `CLOUD_PROVIDER` | `gcp` (default) or `azure` |
| `GCP_PROJECT`, `GCS_BUCKET`, `DOCUMENT_AI_*` | Google Cloud services |
| `AZURE_OPENAI_*`, `AZURE_STORAGE_*`, `AZURE_DOCUMENT_INTELLIGENCE_*` | Azure services |
| `USE_LOCAL_STORAGE`, `LOCAL_UPLOAD_DIR` | Store files on disk for local development |
| `CV_REC_TEAM_ADMINS`, `SUPER_USER_EMAILS` | Hiring team administrators |
| `CORS_ORIGINS`, `SHOW_DOCS`, `PORT`, `WORKERS` | Server settings |

## Testing

```bash
pytest -q
```

Tests run without a database or cloud account. Ports are bound to in-memory fakes in `tests/conftest.py`.

## Deployment

```bash
docker build -t talentdesk-api .
docker run -p 8080:8080 --env-file .env talentdesk-api
```

The image is based on `python:3.11-slim` and includes LibreOffice, Arabic and Latin fonts, and headless Chromium. `requirements.txt` pins the exact tested versions; `pyproject.toml` lists the direct dependencies.

## Related

- [Talent-Desk-Frontend](https://github.com/Sarib110/Talent-Desk-Frontend): the Angular web app.
