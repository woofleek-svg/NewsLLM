FROM python:3.12.9-slim

LABEL org.opencontainers.image.title="NewsLLM MCP server" \
      org.opencontainers.image.description="NewsLLM MCP query and email server" \
      org.opencontainers.image.source="https://github.com/woofleek-svg/NewsLLM"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 10001 newsllm

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY --chown=newsllm:newsllm server.py .
COPY --chown=newsllm:newsllm themes.json .
COPY --chown=newsllm:newsllm shared ./shared

EXPOSE 8100

USER newsllm

CMD ["python", "-u", "server.py"]
