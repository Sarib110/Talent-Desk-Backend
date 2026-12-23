<div align="center">

# TalentDesk API

**The backend of an AI-assisted recruitment workspace: CV extraction, applicant screening and review, onboarding, and an assistant that knows what is on screen.**

![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-0.117-009688?logo=fastapi&logoColor=white)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-13%2B-4169E1?logo=postgresql&logoColor=white)
![Architecture](https://img.shields.io/badge/Architecture-Hexagonal-6E40C9)
![Cloud](https://img.shields.io/badge/Cloud-GCP%20%7C%20Azure-0A66C2)
![Tests](https://img.shields.io/badge/Tests-pytest-0A9EDC?logo=pytest&logoColor=white)

[Quick start](#quick-start) · [Architecture](#architecture) · [API](#api) · [Configuration](#configuration) · [Access](#signing-in-and-access) · [Testing](#testing) · [Deployment](#deployment) · [Web app](https://github.com/Sarib110/Talent-Desk-Frontend)

<img src="docs/overview.jpg" alt="TalentDesk overview: CVs to check, applicants to screen and review, and new hires" width="900">

</div>

## What it does

TalentDesk takes a candidate from the first CV to the first day. It reads documents, matches people against the job's requirements with an LLM, and leaves every decision to a person.

| Module | What it does |
| --- | --- |
| **General hiring** | Upload a batch of CVs or a workbook, define positions, get structured profiles with scores and the evidence behind them. |
| **Local hiring** | Jobs and adverts synced from Oracle, applicants checked against job rules, document findings, a two-person screening and review, and write-back to Oracle. |
| **Onboarding** | New hires' documents, AI readings of them, and resolving the differences between documents. |
| **Hiring team** | Admins, screeners, reviewers and viewers, scoped to adverts, jobs and applicants. |
| **Assistant** | A recruitment copilot and a per-page chat that reads the screen's data, explains it and proposes edits you apply or discard. Voice input included. |

### Built to be trusted

- **The score is computed, not guessed.** The AI match is counted from the evaluated requirements, never taken from the model's own number.
- **Two people decide.** A screener proposes a verdict and a different person reviews it.
- **Everything is on record.** Every change goes to an append-only audit log.
- **Personal data is protected.** Civil IDs and passport numbers can be encrypted at rest, and old data can be purged automatically.
- **Work survives restarts.** Long AI jobs run from a Postgres queue with retries, backoff and leases.

## Quick start

Run it on your machine with sample data and **no cloud account**. Sign-in, the screens, the team and the sample records work. Reading CVs, AI matching and the assistant need [GCP or Azure credentials](#configuration), and sending a screening verdict needs the Oracle connection.

**You need:** Python 3.11+, Docker (or any PostgreSQL 13+), and Node.js for the [web app](https://github.com/Sarib110/Talent-Desk-Frontend).

**1. Start a database**

```bash
docker run -d --name talentdesk-db -e POSTGRES_PASSWORD=talentdesk -e POSTGRES_DB=talentdesk -p 5432:5432 postgres:16-alpine
```

**2. Install**

```bash
python -m venv .venv
source .venv/bin/activate          # Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -r requirements.txt
playwright install chromium        # renders job advert images
cp .env.example .env
```

**3. Set these in `.env`**

```ini
DATABASE_URL=postgresql://postgres:talentdesk@localhost:5432/talentdesk
USE_LOCAL_STORAGE=true
TEAM_ADMINS=you@example.com
SEED_DEMO=true
```

**4. Run the API** (it creates its tables, and the sample data, on first start)

```bash
uvicorn main:app --port 8080
```

On Windows, add `--loop asyncio:SelectorEventLoop`, because async psycopg does not run on the default Windows event loop.

**5. Make your sign-in link** (in a second terminal, with the virtual environment active)

```bash
python -m talentdesk.invite you@example.com
```

**6. Start the web app** (in the frontend repository)

```bash
npm ci
npm start
```

Open the link from step 5, choose a password, and you are in. `http://localhost:8080/health` says whether the API is up, and `http://localhost:8080/docs` is the interactive API reference.

## Architecture

The code follows **Hexagonal Architecture (Ports and Adapters)**. Business rules sit in the centre and know nothing about HTTP, databases or cloud vendors. Everything external is reached through a port and plugged in at startup, so switching from Google Cloud to Azure is one setting and no use case changes.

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
        STORE["Storage: GCS, Azure Blob, local disk"]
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

### Dependencies point inwards

| Layer | May use | Never uses |
| --- | --- | --- |
| `domain` | Python standard library | application, adapters, FastAPI, psycopg, cloud SDKs |
| `application` | domain, ports | adapters, FastAPI, psycopg, cloud SDKs |
| `adapters/inbound` | application, ports, domain | outbound adapters |
| `adapters/outbound` | ports, domain | inbound adapters |
| `bootstrap` | everything | |

### Ports and adapters

| Port | Responsibility | Adapters |
| --- | --- | --- |
| `persistence` | Jobs, applicants, batches, team, onboarding | PostgreSQL |
| `audit` | Append-only record of changes | PostgreSQL |
| `chat_store` | Assistant conversations, versions, proposals | PostgreSQL, in-memory |
| `storage` | Upload, download and sign files | Google Cloud Storage, Azure Blob, local disk |
| `llm` | Chat and structured generation | Vertex AI Gemini, Azure OpenAI |
| `ocr` | Text from scanned documents | Document AI, Azure Document Intelligence |
| `documents` | PDF reading, Office conversion, previews, advert image | PyMuPDF, LibreOffice, Playwright |
| `hr` | Oracle vacancies, lookups and decision write-back | BigQuery reader, Apigee write-back |
| `speech` | Speech to text for the assistant | Google Cloud Speech |
| `scanning` | Malware scan of uploads | Upload scan service |

### A request, end to end

```mermaid
sequenceDiagram
    autonumber
    participant UI as Web app
    participant R as FastAPI route
    participant G as Auth and team guard
    participant U as Use case
    participant P as Port
    participant A as Adapter

    UI->>R: Request with session cookie (or portal JWT)
    R->>G: Verify session and role
    G-->>R: AuthenticatedUser
    R->>U: Call use case
    U->>P: Ask for data or a service
    P->>A: Delegate to the bound adapter
    A-->>U: Result
    U-->>R: Domain result or application error
    R-->>UI: JSON (400 / 403 / 404 mapped from errors)
```

### Screening and review

```mermaid
stateDiagram-v2
    direction LR
    state "To screen" as S
    state "With the reviewer" as R
    state "Sent back" as B
    state "Decided" as D

    [*] --> S
    S --> R: screener sends a verdict
    R --> D: reviewer approves
    R --> B: reviewer sends it back
    B --> R: screener sends it again
    D --> [*]
```

A verdict is **Suitable**, **Unsuitable** (with a reason from Oracle's list) or **More information needed**. Verdicts and reviews are sent to Oracle, so this flow needs `HR_SOURCE_ENABLED` and `HR_WRITEBACK_ENABLED` with their settings.

## Project structure

```text
talentdesk/
├── domain/                 Pure business rules and records, no I/O
│   ├── local_hiring/       Oracle contract, team rules, mapping, wording, filters
│   ├── scoring.py          The AI match score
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
│   ├── accounts.py         Sign-in, invitations, sessions
│   ├── access_policy.py    Who may call which route
│   ├── tasks.py            Background task worker
│   └── errors.py           InvalidRequest · Forbidden · NotFound
├── adapters/
│   ├── inbound/http/       Routes, auth, access guard, audit, schemas, errors
│   └── outbound/           postgres · storage · llm · ocr · hr · documents · speech
├── bootstrap.py            Composition root: wire() binds every port
├── invite.py               Command line: make a sign-in link
├── cloud.py                Cloud provider selection
└── config.py               Settings and defaults
main.py                     FastAPI application
evals/                      Labelled cases that score the applicant AI
tests/                      pytest suite
```

## API

Everything lives under `/api` and needs a signed-in person: a session cookie, or a JWT signed by the company portal. The interactive reference is at `/docs` (off in production).

| Area | Endpoints |
| --- | --- |
| Health | `GET /health` |
| Signing in | `/api/auth/session`, `sign-in`, `sign-out`, `link`, `set-password`, `change-password` |
| Dashboard | `/api/dashboard`, `/api/dashboard/stamp` |
| CV batches | `/api/batches/...` (upload, positions, review, compare, workbook, shares) |
| Jobs and adverts | `/api/jobs`, `/api/jobs/{job_id}`, `/api/jobs/{job_id}/announcement`, `/api/announcements/...` |
| Applicants | `/api/jobs/{job_id}/applicants/...` (documents, findings, decision, review, Oracle requests) |
| Oracle | `/api/oracle/status`, `lookups`, `sync`, `sync/latest` |
| Hiring team | `/api/team`, `/api/team/members`, `/api/team/scope` |
| Onboarding | `/api/onboarding/candidates/...` |
| Assistant | `/api/chat`, `/api/talk/...`, `/api/talk/speech-to-text` |
| Audit trail | `GET /api/audit` (admins) |

## Configuration

Copy `.env.example` to `.env`. Only `DATABASE_URL` is required to start.

<details open>
<summary><b>Core</b></summary>

| Variable | Default | Purpose |
| --- | --- | --- |
| `DATABASE_URL` | | PostgreSQL connection string |
| `ENV` | `development` | `production` turns on HTTPS-only cookies and hides `/docs` |
| `APP_URL` | `http://localhost:4200` | Web app address used in sign-in links |
| `CORS_ORIGINS` | `*` | The web app's origin when it differs from the API's. Sign-in does not work across origins with `*` |
| `PORT`, `WORKERS` | `8080`, `1` | Server settings |
| `SHOW_DOCS` | `true` | Interactive API reference (never in production) |

</details>

<details>
<summary><b>Cloud, models and storage</b></summary>

| Variable | Default | Purpose |
| --- | --- | --- |
| `CLOUD_PROVIDER` | `gcp` | `gcp` or `azure` |
| `GCP_PROJECT`, `GOOGLE_CLOUD_LOCATION`, `GCS_BUCKET` | | Vertex AI and Cloud Storage |
| `DOCUMENT_AI_PROJECT_ID`, `DOCUMENT_AI_LOCATION`, `DOCUMENT_AI_PROCESSOR_ID` | | OCR on Google Cloud |
| `IMPERSONATE_SERVICE_ACCOUNT` | | Service account to act as |
| `AZURE_OPENAI_*` | | Endpoint, key, version and deployments |
| `AZURE_STORAGE_CONNECTION_STRING`, `AZURE_STORAGE_CONTAINER` | | Azure Blob Storage |
| `AZURE_DOCUMENT_INTELLIGENCE_ENDPOINT`, `..._KEY` | | OCR on Azure |
| `CHAT_MODEL`, `PRO_MODEL` | `gemini-2.5-flash`, `gemini-2.5-pro` | Default models |
| `GEMINI_TIMEOUT_SECONDS`, `GEMINI_MAX_RETRIES` | `180`, `6` | Model call limits |
| `USE_LOCAL_STORAGE`, `LOCAL_UPLOAD_DIR` | `false`, `uploads` | Keep files on disk for local work |

</details>

<details>
<summary><b>Access, privacy and background work</b></summary>

| Variable | Default | Purpose |
| --- | --- | --- |
| `TEAM_ACCESS` | `true` | Role-based access. `false` lets every signed-in person do everything |
| `TEAM_ADMINS` | | Admin emails, comma-separated. Required in production |
| `SUPER_USER_EMAILS` | | Used as admins when `TEAM_ADMINS` is empty |
| `JWT_SECRET_KEY` | | Only inside a company portal: the secret it signs user tokens with |
| `PII_ENCRYPTION_KEYS` | | Encrypt civil IDs and passport numbers. The first key encrypts, all decrypt |
| `PII_INDEX_KEY` | | Search key for civil IDs. Set it before you rotate encryption keys |
| `RETENTION_DAYS` | `0` | Purge non-hired local data untouched this long (`0` keeps it) |
| `TASK_WORKER_ENABLED`, `TASK_WORKER_CONCURRENCY` | `true`, `3` | Background worker |
| `SEED_DEMO` | `false` | Load sample data into an empty database |
| `DEMO_ADMIN_EMAIL`, `DEMO_ADMIN_PASSWORD` | | With `SEED_DEMO` on, create this admin at startup. Ignored in production |

Make an encryption key with:

```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

</details>

<details>
<summary><b>Oracle and company branding</b></summary>

| Variable | Default | Purpose |
| --- | --- | --- |
| `HR_SOURCE_ENABLED`, `HR_BQ_PROJECT` | `false` | Read vacancies and applicants from BigQuery |
| `HR_WRITEBACK_ENABLED` | `false` | Send screening verdicts and reviews to Oracle |
| `HR_APIGEE_BASE_URL`, `HR_APIGEE_API_KEY` | | Write-back gateway (HTTPS only) |
| `HR_SCREENER_ID` | | Oracle user that decisions are sent as, required for write-back |
| `COMPANY_NAME`, `COMPANY_NAME_AR`, `COMPANY_LOGO_PATH` | | Branding on adverts and documents |

</details>

## Signing in and access

There are no default accounts. Put the first admin's email in `TEAM_ADMINS` and make them a one-time link with `python -m talentdesk.invite EMAIL`. Everyone else is added on the Team page, which gives the admin a link to send. The same button resets a forgotten password.

- Passwords are hashed with scrypt. Five wrong tries lock the email for 15 minutes.
- Sessions live in the database behind an HTTP-only, `SameSite=Lax` cookie: 12 hours, or 14 days with "Keep me signed in". Signing out, changing the password or removing the person from the team ends them at once.
- Invitations last 7 days and resets 24 hours, work once, and only their hash is stored.

| Role | Can do |
| --- | --- |
| **Admin** | Everything, including creating and deleting jobs, managing the team and reading the audit trail |
| **Screener** | Works on assigned applicants and sends the first verdict |
| **Reviewer** | Approves verdicts or sends them back, never their own |
| **Viewer** | Reads what they are assigned and changes nothing |

- A role on an advert covers its jobs and applicants. The nearest level wins, role by role.
- A CV batch belongs to whoever created it. The owner or an admin shares it as `editor` or `viewer`. Batches from before owners were recorded are visible to admins only until shared.
- Every route is classified in `application/access_policy.py`. An unclassified route is admin only, and `tests/test_access.py` fails if one is missing.

## AI, data and operations

- **Provenance.** Each applicant stores how the result was made (`llm`, `oracle_rules` or `manual`), with the model, prompt, a hash of the prompt text and the scoring version.
- **Evaluation.** `python evals/run_eval.py` scores the applicant AI against labelled cases in `evals/cases/` and fails below `--min-accuracy` or above `--max-false-passes`. Keep real CVs in `evals/cases/private/` (git-ignored), and run it before changing a prompt or a model.
- **Audit trail.** Every change through `/api` goes to the append-only `audit_log` table (a trigger refuses updates and deletes), with before and after values for deletes, edits, approvals, findings, onboarding and team changes. IDs are masked.
- **Personal data.** With `PII_ENCRYPTION_KEYS` set, civil IDs and passport numbers are encrypted at rest and existing rows are encrypted at startup. Civil ID search matches the full number.
- **Background work.** CV reads, requirement rechecks and the retention purge run from the `task_queue` table, so they survive restarts and run safely on several workers.

## Testing

```bash
pip install pytest
pytest -q
```

The tests need no database and no cloud account: ports are bound to in-memory fakes in `tests/conftest.py`.

To run the Postgres integration tests too, point `TALENTDESK_TEST_DATABASE_URL` at a **throwaway** database. Its `public` schema is dropped.

```bash
docker run -d --rm --name talentdesk-test-pg -e POSTGRES_PASSWORD=test -e POSTGRES_DB=talentdesk -p 55432:5432 postgres:16-alpine
TALENTDESK_TEST_DATABASE_URL=postgresql://postgres:test@localhost:55432/talentdesk pytest -q
```

## Deployment

```bash
docker build -t talentdesk-api .
docker run -p 8080:8080 --env-file .env talentdesk-api
```

The image is `python:3.11-slim` with LibreOffice, Arabic and Latin fonts and headless Chromium. `requirements.txt` pins the tested versions; `pyproject.toml` lists the direct dependencies.

**Before going live**

- [ ] `ENV=production`, served over HTTPS
- [ ] `TEAM_ADMINS` set (the app will not start without it)
- [ ] `CORS_ORIGINS` names the web app, if it is on another origin
- [ ] `PII_ENCRYPTION_KEYS` and `PII_INDEX_KEY` set and backed up
- [ ] `SEED_DEMO` off and no demo admin settings
- [ ] Shared file storage (Cloud Storage or Blob), not `USE_LOCAL_STORAGE`
- [ ] Database backups on

## Troubleshooting

| Symptom | Cause and fix |
| --- | --- |
| The API starts but requests fail | Look for `Database initialisation deferred` in the log: `DATABASE_URL` is wrong or Postgres is down |
| Database errors on Windows | Start uvicorn with `--loop asyncio:SelectorEventLoop` |
| Sign-in works but you are signed out at once | The web app is on another origin: list it in `CORS_ORIGINS`, and keep both on the same site |
| Word files are not previewed | LibreOffice (`soffice`) is not installed |
| Advert images fail | Run `playwright install chromium` |
| Signed in but everything is empty or blocked | Your email is not in `TEAM_ADMINS` and has no role yet |

## Related

- [Talent-Desk-Frontend](https://github.com/Sarib110/Talent-Desk-Frontend): the Angular web app.
