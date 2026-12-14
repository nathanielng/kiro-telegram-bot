# Kiro CLI wrapper for AgentCore Runtime (linux/arm64), used by the Telegram /code command.
# Build context: this directory (webhook/runtime). Adapted from the QrKiro runtime image.
FROM public.ecr.aws/amazonlinux/amazonlinux:2023

RUN dnf install -y --allowerasing curl python3 python3-pip tar gzip unzip which findutils shadow-utils \
    && dnf clean all \
    && pip3 install --no-cache-dir boto3

RUN useradd -m -d /home/agent -u 1000 agent

# Kiro CLI pinned to a tested version and verified by the SHA-256 of the release zip (musl build:
# AL2023's glibc 2.34 is too old for the gnu build). To upgrade, change both args and rebuild.
ARG KIRO_CLI_VERSION=2.35.1
ARG KIRO_CLI_SHA256=59758f69080a341184c520aa34d2245c24ae4d3859f231f591f477709420851f
USER agent
ENV HOME=/home/agent
RUN set -eux; cd /tmp; \
    curl -fsSL -o kirocli.zip "https://prod.download.cli.kiro.dev/stable/${KIRO_CLI_VERSION}/kirocli-aarch64-linux-musl.zip"; \
    echo "${KIRO_CLI_SHA256}  kirocli.zip" | sha256sum -c -; \
    unzip -q kirocli.zip; ./kirocli/install.sh --no-confirm; \
    rm -rf kirocli kirocli.zip; \
    test "$(/home/agent/.local/bin/kiro-cli --version)" = "kiro-cli ${KIRO_CLI_VERSION}"
USER root

COPY server.py /app/server.py
COPY agent/code.json /app/agent/code.json
COPY steering/code.md /app/steering/code.md
RUN chmod -R a+rX /app

ENV PATH="/home/agent/.local/bin:${PATH}" \
    WORKSPACE=/home/agent/work \
    PYTHONUNBUFFERED=1
USER agent
WORKDIR /home/agent
EXPOSE 8080
CMD ["python3", "/app/server.py"]
