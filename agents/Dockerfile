# Container image for the four cost-governance agents, for AgentCore Runtime.
#
# ONE image serves all four roles and AGENT_ROLE selects the row in agents/roles.py. One
# Dockerfile is one documentation snippet; four near-identical ones invite drift and a
# reader cannot tell what differs between the agents without diffing them. The cost is that
# adding a fifth specialist's role entry forces a rebuild — bounded, because each runtime
# pins its own image digest and can stay on the old one.
#
# linux/arm64 only. AgentCore Runtime runs ARM64 microVMs. Build it with an explicit
# platform:
#
#   finch build --platform linux/arm64 -t <tag> agents
#   docker buildx build --platform linux/arm64 -t <tag> --push agents
#
# The entrypoint keeps the ADOT distro in front of the process. ADOT auto-instrumentation is
# what makes the vended spans exist; this image never computes or stamps a cost attribute.
FROM public.ecr.aws/docker/library/python:3.13-slim
# PYTHONUNBUFFERED: the agent's logging must reach CloudWatch as it happens, not at exit.
# PYTHONPATH: the modules are a package (agents/), so the package root is on the path and
# `python main.py` from inside it can still `from agents.common import ...`. No module
# manipulates sys.path; this is the environment's job.
# DOCKER_CONTAINER: bedrock_agentcore.runtime.BedrockAgentCoreApp.run() binds 127.0.0.1
# unless it can tell it is in a container, and it tells by probing /.dockerenv or this
# variable. /.dockerenv is a Docker-specific file that other builders do not create, so the
# variable is set explicitly: without it the server binds loopback inside the microVM and
# AgentCore Runtime cannot reach it. agents/main.py reads the same variable for the MCP
# server the SDK does not start, so both servers follow one rule. Exposure is governed by
# the port publish, not by this bind — the local verification publishes on 127.0.0.1 only,
# and in Runtime the only way in is the InvokeAgentRuntime data-plane API.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DOCKER_CONTAINER=1
# libatomic1 is the one system library this base image is missing, and without it the
# browser step cannot start. Playwright launches a LOCAL Node driver process even when it
# only attaches to a remote browser over CDP, and the node binary bundled in the playwright
# wheel links libatomic.so.1, which python:3.13-slim does not ship. The driver then dies
# with "error while loading shared libraries: libatomic.so.1", Playwright reports
# "Connection closed while reading from the driver", and every finres.step.browser span
# comes back status=error with no title.
# This is the trap that cost a cycle: "no browser binary is needed, because the browser
# runs service-side" is true and does not imply "no system library is needed", because the
# driver is a local process regardless of where the browser runs.
# Measured on this exact image rather than guessed at, so the next deploy does not
# discover a second missing library: `ldd .../playwright/driver/node` under
# public.ecr.aws/docker/library/python:3.13-slim (Debian 13 trixie, aarch64) reports
# libatomic.so.1 as the ONLY unresolved entry — libdl, libm, libstdc++, libgcc_s,
# libpthread and libc all resolve in the base image — and Playwright's own
# soname-to-package table (driver/package/lib/coreBundle.js) maps libatomic.so.1 to the
# Debian package libatomic1. With it installed the driver runs and connect_over_cdp
# reaches the socket. So this is one 81 kB package and NOT the `install-deps` bundle
# Playwright ships (libnss3, libx11-6, the font packages and the rest), whose whole purpose
# is launching a local browser that this image never launches.
RUN apt-get update \
    && apt-get install -y --no-install-recommends libatomic1 \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app/agents
# uv installs the resolved closure from the committed lock, so the dependency list lives in
# exactly one place and two builds of the same commit install the same versions. --frozen
# refuses to re-resolve: if pyproject.toml and uv.lock disagree the build fails here rather
# than producing an image nobody can reproduce. Regenerate the lock with `uv lock` in
# agents/ whenever a dependency changes; it is part of the image's content hash, so a
# dependency upgrade with no source change still produces a new image.
RUN pip install --no-cache-dir uv==0.7.3
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --python-preference only-system
# The entrypoint's `opentelemetry-instrument` and `python` come from that environment.
ENV VIRTUAL_ENV=/app/agents/.venv \
    PATH="/app/agents/.venv/bin:${PATH}"
# Every module main.py imports, and nothing else. No config file and no credential is ever
# copied in: the role comes from AGENT_ROLE and the credentials from the execution role.
COPY __init__.py main.py roles.py ./
COPY common ./common
COPY orchestrator ./orchestrator
COPY market_data ./market_data
COPY quant ./quant
COPY memo_writer ./memo_writer
# Runs as an unprivileged user: nothing in the agent writes to the filesystem.
RUN useradd --create-home --uid 10001 agent && chown -R agent:agent /app
USER agent
# The AgentCore Runtime container contract, per protocol. An HTTP runtime defaults to port
# 8080 and POST /invocations, which is what bedrock_agentcore.runtime serves for the
# orchestrator. An MCP runtime defaults to port 8000 and /mcp, which is what the three
# specialists serve. Both are the service's own defaults, which is why the deployer sends no
# protocolConfiguration.path or port.
EXPOSE 8080
EXPOSE 8000
ENTRYPOINT ["opentelemetry-instrument", "python", "main.py"]
