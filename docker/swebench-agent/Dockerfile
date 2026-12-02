ARG AGENT_IMAGE=ghcr.io/openhands/agent-server@sha256:a0b0038a7ecd4d3f0fb8b5e4dcacaf1c0a01e53db5a7393290db19c1466756cb
ARG TASK_IMAGE=docker.io/swebench/sweb.eval.x86_64.sympy_1776_sympy-20590:latest@sha256:3a282752833ce34730ee0621e22033501c993f45742775ca57f04c9ff27178a0
FROM ${AGENT_IMAGE} AS agent
FROM ${TASK_IMAGE}
USER root
ARG APT_MIRROR=
ARG HARNESS_RECIPE_SHA256=unversioned
LABEL org.coding-agent-eval.build-recipe-sha256="${HARNESS_RECIPE_SHA256}"
LABEL org.coding-agent-eval.apt-mirror="${APT_MIRROR}"
# 此锁定的已发布 manifest 包含 PyInstaller 服务端二进制文件。
COPY --from=agent /usr/local/bin/openhands-agent-server /usr/local/bin/openhands-agent-server
RUN echo '97abaae95836b496831aa216d39dd10ded0146c47071674fa2536e95417b7ecd  /usr/local/bin/openhands-agent-server' | sha256sum -c - \
    && case "${APT_MIRROR}" in \
         "") ;; \
         https://mirrors.aliyun.com/ubuntu/|https://mirrors.ustc.edu.cn/ubuntu/) \
           find /etc/apt -maxdepth 2 -type f \( -name '*.list' -o -name '*.sources' \) \
             -exec sed -i -E "s#https?://(archive|security)\.ubuntu\.com/ubuntu/?#${APT_MIRROR}#g" {} + ;; \
         *) echo '不支持此 APT 镜像源' >&2; exit 64 ;; \
       esac \
    && apt-get -o Acquire::http::Timeout=15 -o Acquire::https::Timeout=15 \
         -o Acquire::Retries=0 -o APT::Update::Error-Mode=any update \
    && apt-get -o Acquire::http::Timeout=15 -o Acquire::https::Timeout=15 \
         -o Acquire::Retries=0 install -y --no-install-recommends tmux tini \
    && rm -rf /var/lib/apt/lists/*
COPY hooks/ /opt/eval-hooks/
ENV PATH=/opt/miniconda3/envs/testbed/bin:/opt/miniconda3/bin:$PATH
ENV OPENHANDS_SUPPRESS_BANNER=1
ENV OPENHANDS_BUILD_GIT_SHA=5f1430ebbec30747efe0d0e5e041fb7be36d782e
ENV OPENHANDS_BUILD_GIT_REF=refs/tags/v1.64.1
ENV LANG=C.UTF-8 LC_ALL=C.UTF-8
ENV LD_LIBRARY_PATH=/usr/lib/x86_64-linux-gnu:/usr/lib
# SDK 默认持久化到 ./workspace；将运行时文件保留在仓库之外。
# DockerWorkspace(working_dir='/testbed') 控制 Agent 的工具工作区。
WORKDIR /
ENTRYPOINT ["tini", "--", "/usr/local/bin/openhands-agent-server"]
