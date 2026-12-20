# HR Recruitment Agent (CV recruitment) API
FROM python:3.11-slim

# LibreOffice converts Word CVs to PDF; the fonts render Arabic and Latin text in previews.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        libreoffice-writer fonts-liberation fonts-dejavu-core fonts-noto-core \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Headless Chromium renders the job advert image.
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
RUN playwright install --with-deps chromium && rm -rf /var/lib/apt/lists/*

COPY talentdesk/ ./talentdesk/
COPY main.py     ./main.py
RUN mkdir -p /app/uploads

ENV PORT=8080
EXPOSE 8080
CMD ["sh", "-c", "uvicorn main:app --host 0.0.0.0 --port ${PORT} --workers ${WORKERS:-1}"]
