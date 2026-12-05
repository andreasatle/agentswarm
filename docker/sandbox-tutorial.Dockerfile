# The sandbox image for running a tutorial's commands (docs/design/repo-tutorial.md): Python, uv, git and curl,
# as a reader's machine would have. Tutorial runs get the network (installs), never keys.
# Build: docker build -t agentswarm/sandbox-tutorial:3.13 -f docker/sandbox-tutorial.Dockerfile docker
FROM python:3.13-slim
RUN apt-get update && apt-get install -y --no-install-recommends git curl ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir uv "pytest>=8,<10"
# The root filesystem is read-only and /tmp small: uv keeps its cache in the mounted copy.
ENV UV_CACHE_DIR=/work/.uv-cache UV_LINK_MODE=copy
