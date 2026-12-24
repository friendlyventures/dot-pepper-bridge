FROM python:3.13-slim@sha256:8ecf205d1da0963036b80808e1d91b2a92c6eb305ecf9e663b5b4934e33d0f1f AS base
WORKDIR /app
COPY worker/container.lock worker/requirements.txt ./
RUN python -m pip install --disable-pip-version-check --no-cache-dir --only-binary=:all: \
    --require-hashes -r container.lock -r requirements.txt && python -m pip check
USER 20001:20001

FROM base AS checks
COPY worker/worker.py worker/test_worker.py deploy/start.py ./
RUN --network=none python -B -m unittest

FROM base
LABEL org.opencontainers.image.source="https://github.com/friendlyventures/dot-codename-bridge" \
      org.opencontainers.image.description="Codename bot worker with optional group replies for a private Dot gateway"
COPY --from=checks /app/worker.py /app/start.py ./
HEALTHCHECK --interval=10s --timeout=5s --start-period=100s --retries=3 CMD ["python", "-B", "/app/start.py", "health"]
ENTRYPOINT ["python", "-B", "/app/start.py"]
