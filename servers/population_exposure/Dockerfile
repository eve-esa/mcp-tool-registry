# syntax=docker/dockerfile:1
FROM python:3.13-slim

WORKDIR /app

# Rasterio needs the Expat runtime when loading its native extension.
RUN apt-get update && apt-get install -y --no-install-recommends libexpat1 && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
# Named context "runtime" is the shared/ directory. The launcher is available
# in every image. A server starts it with python -m eve_mcp_runtime server.py.
COPY --from=runtime eve_mcp_runtime ./eve_mcp_runtime

EXPOSE 8000

ENV PYTHONPATH=/app
CMD ["python", "-m", "eve_mcp_runtime", "server.py"]
