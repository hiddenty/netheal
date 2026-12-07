# netheal demo runner (make demo): demo/run.py with matplotlib and a Docker CLI, run on
# the netpulse network with the host's Docker socket. Base images from versions.env.
ARG PYTHON_IMAGE
ARG DOCKER_CLI_IMAGE
FROM ${DOCKER_CLI_IMAGE} AS dockercli

FROM ${PYTHON_IMAGE}
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HOME=/tmp \
    MPLCONFIGDIR=/tmp
# chaos/*.sh and `netheal bless` drive the lab through the host's Docker daemon.
COPY --from=dockercli /usr/local/bin/docker /usr/local/bin/docker
# Only what demo/run.py imports, at the versions pinned in requirements.txt.
COPY requirements.txt /tmp/requirements.txt
RUN grep -E '^(httpx|pydantic|pyyaml|matplotlib)==' /tmp/requirements.txt > /tmp/demo.txt \
    && pip install --no-cache-dir -r /tmp/demo.txt \
    && rm /tmp/requirements.txt /tmp/demo.txt
ENTRYPOINT ["python", "-m", "demo.run"]
