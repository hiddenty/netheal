# netheal receiver, drift exporter and CLI. Built by `make up` as $NETHEAL_IMAGE;
# base image from versions.env.
ARG PYTHON_IMAGE
FROM ${PYTHON_IMAGE}

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HOME=/tmp

# git: GitPython drives the git binary to read and bless netdrift.
RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Runtime deps only, at the versions pinned in requirements.txt (one source of pins).
COPY requirements.txt /tmp/requirements.txt
RUN grep -E '^(fastapi|uvicorn|httpx|pydantic|prometheus_client|pyyaml|GitPython)==' /tmp/requirements.txt \
        > /tmp/runtime.txt \
    && pip install --no-cache-dir -r /tmp/runtime.txt \
    && rm /tmp/requirements.txt /tmp/runtime.txt

COPY pyproject.toml /app/pyproject.toml
COPY netheal/ /app/netheal/
# Installs the `netheal` CLI (docker exec netheal netheal get srl1). Deps are above.
RUN pip install --no-cache-dir --no-deps /app && rm -rf /app/build /app/*.egg-info
COPY runbooks.yml inventory.yml /app/

# Non-root. docker-compose.yml sets the host UID:GID so audit/ on the bind mount is writable.
USER 1000:1000
EXPOSE 9700
HEALTHCHECK --interval=10s --timeout=3s --start-period=5s \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:9700/healthz', timeout=2)"]
CMD ["uvicorn", "--factory", "netheal.app:create_app", "--host", "0.0.0.0", "--port", "9700"]
