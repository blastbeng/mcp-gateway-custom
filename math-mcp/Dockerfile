FROM python:3.12-slim

# Exact arithmetic and symbolic algebra over MCP, backed by SymPy.
#
# Tools: math_eval, math_algebra, math_solve, math_matrix, math_stats.
#
# The server is stateless and has no network or filesystem access: every call
# parses its own input (a restricted parser, see server.py), computes, and
# returns text. Input caps plus a per-call SIGALRM budget keep a hostile or
# simply huge expression from pinning a CPU.
#
# Pinned on purpose: SymPy's parser/printing output is stable across patch
# releases, and an unpinned mcp 2.x would drop the FastMCP API this server
# uses (same guard as onionclaw, which installs the same mcp line).
RUN pip install --no-cache-dir "mcp==1.30.0" "sympy==1.13.3"

ENV PYTHONUNBUFFERED=1

WORKDIR /app
COPY server.py /app/server.py
# Build/regression test (--entrypoint: the image entrypoint is the server):
#   docker run --rm --entrypoint python3 math-mcp:latest /app/smoke.py
COPY smoke.py /app/smoke.py

# Speaks MCP over stdin/stdout; the gateway owns the process lifecycle.
ENTRYPOINT ["python3", "/app/server.py"]
