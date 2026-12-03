# syntax=docker/dockerfile:1
# Name in Satellite MCP image: same layout as ../../shared/Dockerfile, started
# through the shared launcher so the PNG and GIF a tool names are attached.
FROM python:3.13-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
COPY --from=runtime eve_mcp_runtime /app/eve_mcp_runtime

EXPOSE 8000

ENV PYTHONPATH=/app

CMD ["python", "-m", "eve_mcp_runtime", "server.py"]
