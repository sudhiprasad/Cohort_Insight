FROM docker.io/library/python:3.12-slim AS base
COPY --from=ghcr.io/astral-sh/uv:0.12.14 /uv /usr/local/bin/uv
WORKDIR /service
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PATH="/service/.venv/bin:$PATH"
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project --no-cache
COPY app app

FROM base AS tests
RUN uv sync --locked --no-install-project --no-cache
COPY tests tests
USER 65534:65534
CMD ["python", "-m", "pytest", "-q", "-p", "no:cacheprovider"]

FROM base AS service
USER 65534:65534
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
