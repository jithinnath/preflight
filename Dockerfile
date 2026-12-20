FROM ghcr.io/astral-sh/uv:0.13.13@sha256:b22461f453ec935bce4a4c3f81f6a0b108868936a28d19ba268187a561bb27af AS uv
FROM docker.io/library/python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2 AS python

FROM python AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_NO_CACHE=1 UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
COPY src/ src/
RUN uv sync --locked --no-dev --no-editable

FROM python AS runtime
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHON_DOTENV_DISABLED=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
RUN groupadd --gid 10001 preflight && \
    useradd --uid 10001 --gid 10001 --no-create-home preflight
COPY --from=build /app/.venv .venv
COPY alembic.ini ./
COPY migrations/ migrations/
COPY --chmod=0555 infrastructure/preflight-api/start.sh /usr/local/bin/preflight-start
USER 10001:10001
CMD ["/usr/local/bin/preflight-start"]
