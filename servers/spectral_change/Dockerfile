# syntax=docker/dockerfile:1
# Spectral Change MCP image: same layout as ../../shared/Dockerfile, but it starts
# through eve_mcp_runtime so the PNG / CSV / GeoTIFF files a tool names are attached.
FROM python:3.13-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# .dockerignore excludes .env. CDSE credentials are request headers, not image env.
COPY . .
COPY --from=runtime eve_mcp_runtime /app/eve_mcp_runtime

EXPOSE 8000

ENV PYTHONPATH=/app

CMD ["python", "-m", "eve_mcp_runtime", "server.py"]
