ARG AGENT_IMAGE=ghcr.io/openhands/agent-server@sha256:a0b0038a7ecd4d3f0fb8b5e4dcacaf1c0a01e53db5a7393290db19c1466756cb
ARG TASK_IMAGE=docker.io/swebench/sweb.eval.x86_64.sympy_1776_sympy-20590:latest@sha256:3a282752833ce34730ee0621e22033501c993f45742775ca57f04c9ff27178a0
FROM ${AGENT_IMAGE} AS agent
FROM ${TASK_IMAGE}
USER root
# This pinned published manifest contains the PyInstaller server binary.
COPY --from=agent /usr/local/bin/openhands-agent-server /usr/local/bin/openhands-agent-server
RUN echo '97abaae95836b496831aa216d39dd10ded0146c47071674fa2536e95417b7ecd  /usr/local/bin/openhands-agent-server' | sha256sum -c - \
    && apt-get update && apt-get install -y --no-install-recommends tmux tini \
    && rm -rf /var/lib/apt/lists/*
ENV PATH=/opt/miniconda3/envs/testbed/bin:/opt/miniconda3/bin:$PATH
ENV OPENHANDS_SUPPRESS_BANNER=1
ENV OPENHANDS_BUILD_GIT_SHA=5f1430ebbec30747efe0d0e5e041fb7be36d782e
ENV OPENHANDS_BUILD_GIT_REF=refs/tags/v1.64.1
ENV LANG=C.UTF-8 LC_ALL=C.UTF-8
ENV LD_LIBRARY_PATH=/usr/lib/x86_64-linux-gnu:/usr/lib
# SDK persistence defaults to ./workspace; keep runtime files outside the repo.
# DockerWorkspace(working_dir='/testbed') controls the agent's tool workspace.
WORKDIR /
ENTRYPOINT ["tini", "--", "/usr/local/bin/openhands-agent-server"]
