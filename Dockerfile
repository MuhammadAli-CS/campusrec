# CampusRec web app.
#   docker build -t campusrec .                                  # with semantic matching (~1 GB image)
#   docker build -t campusrec --build-arg WITH_EMBEDDINGS=0 .    # TF-IDF only (~300 MB)
#   docker run -p 8000:8000 -v campusrec-data:/app/data --env-file .env campusrec
FROM python:3.11-slim

ARG WITH_EMBEDDINGS=1
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    HF_HOME=/app/.cache/huggingface \
    CAMPUSREC_DB=/app/data/campusrec.db

WORKDIR /app
COPY requirements.txt requirements-embeddings.txt ./
RUN pip install -r requirements.txt \
 && if [ "$WITH_EMBEDDINGS" = "1" ]; then \
      pip install torch --index-url https://download.pytorch.org/whl/cpu \
      && pip install -r requirements-embeddings.txt \
      && python -c "from sentence_transformers import SentenceTransformer; SentenceTransformer('all-MiniLM-L6-v2')"; \
    fi

COPY campusrec ./campusrec
COPY web ./web
COPY evals/personas.json ./evals/personas.json
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh

# The entrypoint starts as root only to fix the data volume's ownership, then runs the server as `app`.
RUN useradd --create-home --uid 10001 app && mkdir -p /app/data && chown -R app /app \
 && sed -i 's/\r$//' /usr/local/bin/docker-entrypoint.sh && chmod +x /usr/local/bin/docker-entrypoint.sh
ENV CAMPUSREC_EMBEDDINGS=${WITH_EMBEDDINGS}

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/status', timeout=4)"
ENTRYPOINT ["docker-entrypoint.sh"]
# --proxy-headers: behind Caddy or Fly's proxy, trust X-Forwarded-* so redirects keep https.
CMD ["python", "-m", "uvicorn", "campusrec.api:app", "--host", "0.0.0.0", "--port", "8000", \
     "--proxy-headers", "--forwarded-allow-ips", "*"]
