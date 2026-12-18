# Runs the DepGuard MCP server over stdio with the project mounted at /workspace:
#   docker build -t depguard-mcp .
#   docker run -i --rm -v "$PWD:/workspace" depguard-mcp
FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim
WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN uv pip install --system --no-cache .
ENV DEPGUARD_CACHE_DIR=/cache
VOLUME ["/cache"]
WORKDIR /workspace
ENTRYPOINT ["depguard-mcp", "--root", "/workspace"]
