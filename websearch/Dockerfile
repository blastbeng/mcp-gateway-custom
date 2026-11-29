# Local keyless web search MCP.
#
# Built on this stack's own playwright-mcp image (a thin wrapper on
# mcr.microsoft.com/playwright/mcp:vX.Y.Z, version tracked by
# playwright/VERSION), so the Chromium binary is shared (no second ~400 MB
# download) and the Playwright version matches the browser baked at
# /ms-playwright. The server itself is dependency-free CommonJS: `playwright` is
# the only module it requires, and it resolves from /app/node_modules.
FROM playwright-mcp:latest

# Files live under /app so Node resolves `playwright` from the base image.
# smoke.js is baked in as well: the candidate check runs it inside the image
# (a host bind mount cannot work — the checker container's paths are not the
# daemon's).
COPY server.cjs search.cjs browser.cjs smoke.js /app/websearch/

# 256 MB was the old cap and it was too tight: the heap climbed to it after
# ~1 h of queries and V8 aborted the process mid-`web_search`. The container
# runs with --memory 2Gb and a full search peaks at ~380 MB (Node + Chromium),
# so 768 MB leaves the browser room while removing the artificial ceiling.
# browser.cjs recycles the browser (query/age/heap budget) so the heap should
# never get near it anyway.
ENV BROWSER_HEADLESS=true \
    NODE_OPTIONS=--max-old-space-size=768

ENTRYPOINT ["node", "/app/websearch/server.cjs"]
