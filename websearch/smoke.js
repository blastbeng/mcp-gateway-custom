#!/usr/bin/env node
'use strict';

/**
 * Smoke test for a candidate websearch-mcp image.
 *
 * Drives the real stdio MCP server (initialize -> tools/call
 * web_search_status) rather than importing a module, so it fails if server.cjs,
 * search.cjs or the `playwright` module it requires are broken. It uses
 * web_search_status on purpose: no network, no search engine, no cache — the
 * check must not depend on an IP that is being throttled today.
 *
 * Run inside the candidate image (mcp-image-checker does this on every rebuild):
 *   docker run --rm --entrypoint node websearch-mcp:candidate /app/websearch/smoke.js
 *
 * It is baked into the image by websearch/Dockerfile: a `-v` source would be
 * resolved by the HOST daemon, and the checker container's own paths do not
 * exist there.
 *
 * Node builtins only.
 */

const { spawn } = require('node:child_process');
const readline = require('node:readline');

const TIMEOUT_MS = Number(process.env.SMOKE_TIMEOUT_MS || 60000);
const child = spawn('node', ['/app/websearch/server.cjs'], { stdio: ['pipe', 'pipe', 'pipe'] });

function fail(message) {
  console.error(`SMOKE FAIL: ${message}`);
  try {
    child.kill('SIGKILL');
  } catch (err) {
    /* already gone */
  }
  process.exit(1);
}

const timer = setTimeout(() => fail(`no answer within ${TIMEOUT_MS} ms`), TIMEOUT_MS);

child.stderr.on('data', (chunk) => {
  const text = chunk.toString().trim();
  if (text) console.error(`[server] ${text.split('\n').slice(-1)[0].slice(0, 300)}`);
});
child.on('error', (err) => fail(`could not spawn the server: ${err.message}`));
child.on('exit', (code, signal) => fail(`server exited early (code=${code} signal=${signal})`));

function send(message) {
  child.stdin.write(`${JSON.stringify(message)}\n`);
}

readline.createInterface({ input: child.stdout }).on('line', (line) => {
  let message;
  try {
    message = JSON.parse(line);
  } catch (err) {
    return;
  }
  if (message.id === 1) {
    if (!message.result) return fail(`initialize returned an error: ${JSON.stringify(message.error)}`);
    send({
      jsonrpc: '2.0',
      id: 2,
      method: 'tools/call',
      params: { name: 'web_search_status', arguments: {} },
    });
    return;
  }
  if (message.id === 2) {
    if (message.error) return fail(`web_search_status returned an error: ${JSON.stringify(message.error)}`);
    const text = (message.result?.content || []).map((part) => part.text || '').join('');
    let status;
    try {
      status = JSON.parse(text);
    } catch (err) {
      return fail(`web_search_status did not return JSON: ${text.slice(0, 200)}`);
    }
    if (!Array.isArray(status.lanes) || !status.lanes.length) return fail('status has no lanes');
    if (!status.browser) return fail('status has no browser counters');
    clearTimeout(timer);
    console.log(`SMOKE OK: websearch answers web_search_status (lanes: ${status.lanes.join(',')}; ` +
      `heap ${status.browser.heapUsedMb}MB)`);
    try {
      child.kill('SIGKILL');
    } catch (err) {
      /* already gone */
    }
    process.exit(0);
  }
});

send({
  jsonrpc: '2.0',
  id: 1,
  method: 'initialize',
  params: {
    protocolVersion: '2025-03-26',
    capabilities: {},
    clientInfo: { name: 'websearch-smoke', version: '1.0' },
  },
});
send({ jsonrpc: '2.0', method: 'notifications/initialized' });
