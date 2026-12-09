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
RUN apt-get update && apt-get install -y --no-install-recommends default-jre-headless unzip curl \
    && rm -rf /var/lib/apt/lists/* \
    && curl -fsSL --retry 3 https://github.com/pmd/pmd/releases/download/pmd_releases/7.16.0/pmd-dist-7.16.0-bin.zip -o /tmp/pmd.zip \
    && echo "8f9fed9eaac4fb1fb9882f8820570dcb1d8647ada158437ba28424a07a48edfd  /tmp/pmd.zip" | sha256sum -c - \
    && unzip -q /tmp/pmd.zip -d /opt && rm /tmp/pmd.zip \
    && ln -s /opt/pmd-bin-7.16.0/bin/pmd /usr/local/bin/pmd && pmd --version
RUN npm install --prefix /opt/eslint @typescript-eslint/parser@8 typescript@5 --legacy-peer-deps && npm cache clean --force
COPY docker/eslint.config.cjs /opt/eslint/eslint.config.cjs
ENV AUTOREFACTOR_ESLINT_CONFIG=/opt/eslint/eslint.config.cjs
COPY README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir --no-deps .
ENV AUTOREFACTOR_CHAT_BACKEND=agent AUTOREFACTOR_EMBED_BACKEND=none
EXPOSE 8765
CMD ["autorefactor-mcp"]
