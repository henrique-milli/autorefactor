FROM docker.io/library/python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    AUTOREFACTOR_PROFILE=full \
    AUTOREFACTOR_MCP_TRANSPORT=streamable-http \
    AUTOREFACTOR_MCP_HOST=0.0.0.0

RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates nodejs npm \
    && rm -rf /var/lib/apt/lists/* \
    && npm install -g eslint@9 && npm cache clean --force
WORKDIR /app
COPY pyproject.toml ./
RUN python -c 'import tomllib; print(*tomllib.load(open("pyproject.toml", "rb"))["project"]["dependencies"], sep="\n")' > requirements.txt \
    && pip install --no-cache-dir -r requirements.txt ruff 'semgrep>=1.80'
COPY README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir --no-deps .
ENV AUTOREFACTOR_CHAT_BACKEND=agent AUTOREFACTOR_EMBED_BACKEND=none
EXPOSE 8765
CMD ["autorefactor-mcp"]
