# TalentDesk Backend

The TalentDesk recruitment API. The web app is in Talent-Desk-Frontend.

Python 3.11, FastAPI, hexagonal layout. The API is served under `/api`. It creates its own tables in PostgreSQL
on startup.

```
talentdesk/
  domain/           pure rules and records, no I/O
  application/      use cases; talks to the outside only through application/ports
  adapters/
    inbound/http/   FastAPI routes, auth, request schemas
    outbound/       Postgres, storage, OCR, LLM, KOC/Oracle, documents, speech
  bootstrap.py      wire(): binds every port to its adapter
```

```
python -m venv .venv
.venv\Scripts\activate          # Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
playwright install chromium
copy .env.example .env          # then fill in JWT_SECRET_KEY, DATABASE_URL and the cloud settings
uvicorn main:app --port 8080
```

Container:

```
docker build -t talentdesk-backend .
docker run -p 8080:8080 --env-file .env talentdesk-backend
```

`requirements.txt` holds the exact tested versions; `pyproject.toml` lists the direct dependencies.
On Windows, run the server in Docker or WSL: async psycopg cannot use Windows' default event loop.
