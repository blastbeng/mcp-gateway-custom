#!/usr/bin/env node
'use strict';

/**
 * Smoke test for a candidate playwright-mcp image.
 *
 * `docker build` only proves the layers were written. This drives the real
 * server over stdio exactly the way the gateway does — initialize, then
 * `browser_navigate` — so a candidate that cannot launch Chromium is rejected
 * BEFORE it is tagged `playwright-mcp:latest`. mcp-image-checker runs it on
 * every upgrade; run it by hand with:
 *
 *   docker run --rm --entrypoint node playwright-mcp:candidate /app/smoke.js
 *
 * It is baked into the image by playwright/Dockerfile: a `-v` source would be
 * resolved by the HOST daemon, and the checker container's own paths do not
 * exist there.
 *
 * Node builtins only: the checker image carries no dependencies of this repo.
 */

const { spawn } = require('node:child_process');
const fs = require('node:fs');
const readline = require('node:readline');

const TIMEOUT_MS = Number(process.env.SMOKE_TIMEOUT_MS || 120000);
const CLI = '/app/cli.js';
const ARGS = ['--headless', '--browser', 'chromium', '--no-sandbox'];

function version() {
  try {
    return JSON.parse(fs.readFileSync('/app/package.json', 'utf8')).version || 'unknown';
  } catch (err) {
    return 'unknown';
  }
}

function fail(message, child) {
  console.error(`SMOKE FAIL (v${version()}): ${message}`);
  try {
    child.kill('SIGKILL');
  } catch (err) {
    /* already gone */
  }
  process.exit(1);
}

const child = spawn('node', [CLI, ...ARGS], { stdio: ['pipe', 'pipe', 'pipe'] });
const timer = setTimeout(() => fail(`no answer within ${TIMEOUT_MS} ms`, child), TIMEOUT_MS);

let initialized = false;
let navigated = false;

function send(message) {
  child.stdin.write(`${JSON.stringify(message)}\n`);
}

child.stderr.on('data', (chunk) => {
  const text = chunk.toString().trim();
  if (text) console.error(`[server] ${text.split('\n').slice(-1)[0].slice(0, 300)}`);
});

child.on('error', (err) => fail(`could not spawn the server: ${err.message}`, child));
child.on('exit', (code, signal) => {
  if (!navigated) fail(`server exited early (code=${code} signal=${signal})`, child);
});

const rl = readline.createInterface({ input: child.stdout });
rl.on('line', (line) => {
  let message;
  try {
    message = JSON.parse(line);
  } catch (err) {
    return; // not a protocol frame
  }
  if (message.id === 1) {
    if (!message.result) return fail(`initialize returned an error: ${JSON.stringify(message.error)}`, child);
    initialized = true;
    send({
      jsonrpc: '2.0',
      id: 2,
      method: 'tools/call',
      params: { name: 'browser_navigate', arguments: { url: 'about:blank' } },
    });
    return;
  }
  if (message.id === 2) {
    if (message.error) return fail(`browser_navigate returned an error: ${JSON.stringify(message.error)}`, child);
    const text = JSON.stringify(message.result || {});
    if (!/about:blank/.test(text)) return fail(`browser_navigate did not reach about:blank: ${text.slice(0, 300)}`, child);
    navigated = true;
    clearTimeout(timer);
    console.log(`SMOKE OK: playwright-mcp v${version()} launches Chromium and answers browser_navigate`);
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
    clientInfo: { name: 'playwright-mcp-smoke', version: '1.0' },
  },
});
send({ jsonrpc: '2.0', method: 'notifications/initialized' });

// Guard against a server that never even answers initialize.
setTimeout(() => {
  if (!initialized) fail('initialize never answered', child);
}, Math.min(TIMEOUT_MS, 60000));
