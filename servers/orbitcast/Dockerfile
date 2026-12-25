# syntax=docker/dockerfile:1
# OrbitCast MCP image: same layout as ../../shared/Dockerfile, started
# through the shared launcher so the GeoJSON and PNG a tool names are attached.
FROM python:3.13-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
COPY --from=runtime eve_mcp_runtime /app/eve_mcp_runtime

# Orbits of every active satellite from CelesTrak (SatChecker when CelesTrak does not answer) and ESA's
# Sentinel-1/2 plans, read before any online request (orbitcast/snapshot.py). deploy.yaml rebuilds the image
# daily, so they are normally under a day old. If neither CelesTrak nor SatChecker can be reached, the build
# fails and the previous image keeps running; if ESA cannot, the build goes on and the server downloads the
# plans itself.
RUN python -m orbitcast.snapshot

EXPOSE 8000

ENV PYTHONPATH=/app

CMD ["python", "-m", "eve_mcp_runtime", "server.py"]
