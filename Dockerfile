FROM python:3.15-slim@sha256:0f67aa500f18586fe4e9bb124c4431661e28e5254fddab76027fc8b8fc751b8a AS base
WORKDIR /app
COPY worker/container.lock worker/requirements.txt ./
RUN python -m pip install --disable-pip-version-check --no-cache-dir --only-binary=:all: \
    --require-hashes -r container.lock -r requirements.txt && python -m pip check
USER 20001:20001

FROM base AS checks
COPY worker/worker.py worker/test_worker.py deploy/start.py ./
RUN --network=none python -B -m unittest

FROM base
LABEL org.opencontainers.image.source="https://github.com/friendlyventures/dot-pepper-bridge" \
      org.opencontainers.image.description="Pepper bot worker with optional group replies for a private Dot gateway"
COPY --from=checks /app/worker.py /app/start.py ./
HEALTHCHECK --interval=10s --timeout=5s --start-period=100s --retries=3 CMD ["python", "-B", "/app/start.py", "health"]
ENTRYPOINT ["python", "-B", "/app/start.py"]
