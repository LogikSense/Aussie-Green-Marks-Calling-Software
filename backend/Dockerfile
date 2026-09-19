# API and worker image. One image, two commands: the API serves HTTP, the
# worker dials, reconciles, rotates and delivers webhooks. Which one a container
# is comes from its command, not from a build argument, so both are always
# built from the same code.
#
# Migrations are deliberately not run on container start: two API replicas
# starting at once would race to migrate. `docker compose` runs them as a
# one-shot step before the API comes up; a deploy pipeline does the same.

# ---- build: compile wheels once, on an image that has the toolchain
FROM python:3.11.9-slim AS build
ENV PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_CACHE_DIR=1
WORKDIR /wheels
COPY requirements.txt .
RUN pip wheel --wheel-dir /wheels -r requirements.txt

# ---- runtime: no compiler, no build cache, not root
FROM python:3.11.9-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1 \
    ENV_FILE=""
RUN groupadd --system app && useradd --system --gid app --home /app app \
 && apt-get update && apt-get install -y --no-install-recommends curl \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY --from=build /wheels /wheels
COPY requirements.txt .
RUN pip install --no-index --find-links /wheels -r requirements.txt && rm -rf /wheels
COPY --chown=app:app . .
USER app
EXPOSE 8000
# Liveness only: the API answers this without touching a dependency. Readiness
# is /api/v1/health/ready and is for the load balancer, not the container.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD curl -fsS http://127.0.0.1:8000/api/v1/health || exit 1
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips=*"]
