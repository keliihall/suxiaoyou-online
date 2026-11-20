# Build context is the repository root. A ZAP instance belongs to exactly one tenant.
FROM eclipse-temurin:17-jdk-noble@sha256:e7984fb69c35910b108a5070b30631c8d350142317b91a5f57313d753fd69987
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/scanner/home
RUN apt-get update \
    && apt-get install -y --no-install-recommends python3 curl ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 scanner \
    && useradd --uid 10001 --gid 10001 --home-dir /scanner/home --no-create-home scanner \
    && mkdir -p /scanner /opt/scanner \
    && chown 10001:10001 /scanner
COPY deploy/cloud/zap-sources.json deploy/cloud/prepare-zap.py /opt/scanner/
RUN python3 /opt/scanner/prepare-zap.py --cache /tmp/zap-sources --destination /opt/zap \
    && rm -rf /tmp/zap-sources
COPY deploy/cloud/zap-worker.py /opt/scanner/zap-worker.py
USER 10001:10001
WORKDIR /scanner
# No EXPOSE or published ports: use --network container:<tenant-runtime>.
# Mount a distinct scanner state volume per tenant; never share sessions/reports.
HEALTHCHECK --interval=15s --timeout=5s --start-period=60s --retries=4 \
    CMD python3 /opt/scanner/zap-worker.py --healthcheck
CMD ["python3", "/opt/scanner/zap-worker.py"]
