# Playwright MCP: Microsoft's own image, one stable release of @playwright/mcp.
#
# Why not mcp/playwright:latest (Docker Hub): that repository has a single
# `latest` tag, frozen at 2026-06-26 and shipping @playwright/mcp 0.0.76 with
# playwright 1.61.0-alpha-1781023400000. Microsoft publishes VERSIONED stable
# images on MCR instead (`mcr.microsoft.com/playwright/mcp:vX.Y.Z`, one tag per
# @playwright/mcp release), and that is what this wrapper builds on. The
# version is pinned in playwright/VERSION, the only place it is written:
# mcp-image-checker compares it with the MCR tag list and moves it forward to
# the newest stable release (see the "Playwright MCP" block in docker-compose).
#
# Note on "alpha": every stable @playwright/mcp release depends on a playwright
# *next* snapshot by upstream design (0.0.86 -> 1.66.0-alpha-2026-11-18, while
# playwright stable is 1.65.1). A stable MCP server is therefore the best
# available "stable"; pinning playwright stable under it would run untested
# code, so this image leaves that dependency exactly as Microsoft ships it.
#
# The wrapper exists for the stale profile lock: Playwright refuses to start
# when it finds a SingletonLock in the persistent profile, and it decides
# "locked" with a bare kill(pid, 0). After a container restart that check
# matches an unrelated process in the new PID namespace, so every second start
# failed with "Browser is already in use" — see entrypoint.sh.
#
# Everything else (Chromium at /ms-playwright, user node/uid 1000,
# HOME=/home/node, /app/cli.js) is inherited untouched; websearch/ builds on
# this image so the stack has ONE Chromium and ONE playwright version.
ARG PW_MCP_VERSION=0.0.86
FROM mcr.microsoft.com/playwright/mcp:v${PW_MCP_VERSION}

ARG PW_MCP_VERSION
LABEL io.aiderdesk.playwright-mcp.version="${PW_MCP_VERSION}" \
      io.aiderdesk.playwright-mcp.base="mcr.microsoft.com/playwright/mcp:v${PW_MCP_VERSION}"

COPY --chmod=755 entrypoint.sh /usr/local/bin/playwright-mcp

ENTRYPOINT ["/usr/local/bin/playwright-mcp"]

# The candidate check runs inside this image (the "Playwright MCP: stable
# release tracking" block of mcp-image-checker): baked in so the check needs no
# host bind mount — docker -v sources are resolved by the HOST daemon, so a
# path visible inside the checker container would not exist there.
COPY --chmod=755 smoke.js /app/smoke.js
