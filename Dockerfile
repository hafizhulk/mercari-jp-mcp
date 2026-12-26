FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.13.15 /uv /bin/uv
WORKDIR /app

ENV PYTHONUNBUFFERED=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never \
    MERCARI_MCP_TRANSPORT=http MERCARI_MCP_DATA_DIR=/data/watchlist \
    FASTMCP_HOME=/data/fastmcp

COPY pyproject.toml uv.lock README.md ./
RUN uv sync --locked --no-dev --no-install-project

COPY server.py remote_config.py mercari_client.py patches.py watchlist.py watch_run.py ./
EXPOSE 8080
CMD ["/app/.venv/bin/python", "server.py"]
