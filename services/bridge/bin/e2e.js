#!/usr/bin/env node
import { spawn } from 'node:child_process';
import { createHash, randomBytes } from 'node:crypto';
import { readFile, writeFile } from 'node:fs/promises';
import http from 'node:http';
import path from 'node:path';
import { setTimeout as sleep } from 'node:timers/promises';
import { Command } from 'commander';
import { decodeJwt } from 'jose';

/**
 * Logs a tagged line, e.g. "[upload] POST /api/remediations 201 (812ms)".
 *
 * @param {string} tag - step name
 * @param {...any} args - console.log args
 */
function log(tag, ...args) {
  console.log(`${new Date().toISOString().slice(11, 19)} [${tag}]`, ...args);
}

/**
 * Logs a value as indented JSON under a tag.
 *
 * @param {string} tag - step name
 * @param {string} label - what is being dumped
 * @param {any} value - value to print
 */
function dump(tag, label, value) {
  log(tag, `${label}:\n${JSON.stringify(value, null, 2)}`);
}

/**
 * An error carrying an HTTP response body, so failures print what the server said.
 */
class HttpError extends Error {
  /**
   * @param {string} message
   * @param {Object} [opts={}]
   * @param {number} [opts.status] - response status
   * @param {any} [opts.body] - parsed JSON or raw text body
   */
  constructor(message, opts = {}) {
    super(message);
    this.name = 'HttpError';
    this.status = opts.status;
    this.body = opts.body;
  }
}

/**
 * Reads a response body as JSON when possible, otherwise as text.
 *
 * @param {Response} res
 * @returns {Promise<any>}
 */
async function readBody(res) {
  const text = await res.text();
  try {
    return JSON.parse(text);
  } catch {
    return text;
  }
}

/**
 * Formats seconds as "1m05s".
 *
 * @param {number} secs
 * @returns {string}
 */
function duration(secs) {
  const s = Math.max(0, Math.round(secs));
  return s >= 60 ? `${Math.floor(s / 60)}m${String(s % 60).padStart(2, '0')}s` : `${s}s`;
}

/**
 * Checks the bridge is reachable before asking anyone to log in.
 *
 * @param {Object} opts - cli options
 * @returns {Promise<void>}
 * @throws {Error} when the bridge can't be reached or isn't healthy
 */
async function checkHealth(opts) {
  const url = `${opts.url}/health`;
  log('health', `GET ${url}`);
  let res;
  try {
    res = await fetch(url);
  } catch (e) {
    throw new Error(`bridge unreachable at ${opts.url}: ${e.cause?.message || e.message}`);
  }
  const body = await readBody(res);
  log('health', `${res.status}`, typeof body === 'string' ? body : JSON.stringify(body));
  if (!res.ok) throw new HttpError('bridge health check failed', { status: res.status, body });
}

/**
 * Checks the API key before asking anyone to log in. The bridge checks the key
 * before the user token, so a request with no X-User-Token tells them apart:
 * "invalid api key" means a bad key, anything about the user token means the
 * key is good, and a 404 means the REST API isn't mounted (no API_KEYS).
 *
 * @param {Object} opts - cli options
 * @returns {Promise<void>}
 * @throws {HttpError} when the key is rejected or the API is missing
 */
async function checkApiKey(opts) {
  const res = await fetch(`${opts.url}/api/remediations`, { headers: { Authorization: `Bearer ${opts.apiKey}` } });
  const body = await readBody(res);
  if (res.status === 404) throw new HttpError('REST API not found; is API_KEYS set on the bridge?', { status: 404, body });
  if (body?.error === 'invalid api key') throw new HttpError('bridge rejected the api key', { status: res.status, body });
  log('health', `api key accepted (without a user token the bridge says: ${res.status} ${body?.error || ''})`);
}

/**
 * POSTs a form to a Keycloak OIDC endpoint.
 *
 * @param {string} url - endpoint url
 * @param {Object} params - form fields
 * @returns {Promise<{res: Response, body: any}>}
 */
async function postForm(url, params) {
  const res = await fetch(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
    body: new URLSearchParams(params)
  });
  return { res, body: await readBody(res) };
}

/**
 * Builds the client auth fields sent with every Keycloak request.
 *
 * @param {Object} opts - cli options
 * @returns {Object}
 */
function clientFields(opts) {
  const fields = { client_id: opts.clientId };
  if (opts.clientSecret) fields.client_secret = opts.clientSecret;
  return fields;
}

/**
 * Logs the claims the bridge cares about, so token problems are obvious.
 *
 * @param {string} accessToken
 * @param {Object} opts - cli options
 */
function logClaims(accessToken, opts) {
  const claims = decodeJwt(accessToken);
  const left = claims.exp ? claims.exp - Date.now() / 1000 : NaN;
  log('auth', `user=${claims.preferred_username} email=${claims.email || '-'} azp=${claims.azp}`);
  log('auth', `iss=${claims.iss} expires in ${duration(left)}`);
  if (claims.azp !== opts.clientId) log('auth', `WARNING: azp ${claims.azp} != requested client ${opts.clientId}`);
  if (opts.verbose) dump('auth', 'access token claims', claims);
}

/**
 * Turns a token endpoint response into a session.
 *
 * @param {Object} body - token response
 * @returns {{accessToken: string, refreshToken: string|null, expiresAt: number}}
 */
function toSession(body) {
  return {
    accessToken: body.access_token,
    refreshToken: body.refresh_token || null,
    expiresAt: Date.now() + (body.expires_in || 60) * 1000
  };
}

/**
 * Opens a url in the user's browser; failures are ignored since the url is
 * also printed for copy/paste.
 *
 * @param {string} url
 */
function openBrowser(url) {
  const [cmd, args] = process.platform === 'darwin' ? ['open', [url]]
    : process.platform === 'win32' ? ['cmd', ['/c', 'start', '', url]]
      : ['xdg-open', [url]];
  try {
    const child = spawn(cmd, args, { detached: true, stdio: 'ignore' });
    child.on('error', () => log('auth', `could not run ${cmd}; open the url above by hand`));
    child.unref();
  } catch {
    log('auth', 'could not open a browser; open the url above by hand');
  }
}

/**
 * Sends a small plain text page to the browser.
 *
 * @param {http.ServerResponse} res
 * @param {number} status
 * @param {string} text
 */
function sendPage(res, status, text) {
  res.writeHead(status, { 'Content-Type': 'text/plain; charset=utf-8', Connection: 'close' });
  res.end(text + '\n');
}

/**
 * Waits for Keycloak to redirect the browser back to a one-shot loopback
 * server, the same pattern digtk auth login uses (exec/digtk/lib/auth.py).
 *
 * @param {Object} opts
 * @param {number} opts.port - loopback port to listen on
 * @param {string} opts.state - value the callback must echo back
 * @param {number} opts.timeoutMs - give up after this long
 * @param {Function} opts.onListening - called once the server is up
 * @returns {Promise<string>} the authorization code
 * @throws {Error} on timeout, a Keycloak error, or a port that's in use
 */
function waitForCallback(opts) {
  return new Promise((resolve, reject) => {
    let timer;
    const server = http.createServer((req, res) => {
      const url = new URL(req.url, `http://localhost:${opts.port}`);
      if (req.method !== 'GET' || url.pathname !== '/callback') return sendPage(res, 404, 'not found');
      const q = url.searchParams;
      log('auth', `callback received (${[...q.keys()].join(', ')})`);
      if (q.get('state') !== opts.state) {
        log('auth', 'WARNING: callback state mismatch, ignoring it (stale or forged login)');
        return sendPage(res, 400, 'Login callback had a missing or mismatched state; ignoring it.');
      }
      if (q.get('error')) {
        sendPage(res, 400, `Login failed: ${q.get('error_description') || q.get('error')}`);
        return finish(new HttpError(`login failed: ${q.get('error')}`, {
          body: { error: q.get('error'), error_description: q.get('error_description') }
        }));
      }
      if (!q.get('code')) {
        sendPage(res, 400, 'Login callback did not include a code.');
        return finish(new Error('login callback did not include a code'));
      }
      sendPage(res, 200, 'Login complete, you can close this tab and return to the terminal.');
      finish(null, q.get('code'));
    });

    /**
     * Settles once and shuts the server down.
     *
     * @param {Error|null} err
     * @param {string} [code]
     */
    function finish(err, code) {
      clearTimeout(timer);
      server.close();
      server.closeAllConnections?.();
      if (err) reject(err);
      else resolve(code);
    }

    server.on('error', e => finish(e.code === 'EADDRINUSE'
      ? new Error(`port ${opts.port} is in use; pick another with --port (and allow it as a redirect uri)`)
      : e));
    timer = setTimeout(() => finish(new Error(`login timed out after ${duration(opts.timeoutMs / 1000)}`)), opts.timeoutMs);
    server.listen(opts.port, '127.0.0.1', () => opts.onListening());
  });
}

/**
 * Logs in with the authorization code flow + PKCE, catching the redirect on a
 * localhost server: prints (and opens) the Keycloak login url, waits for the
 * callback, then exchanges the code for tokens.
 *
 * @param {Object} opts - cli options
 * @returns {Promise<{accessToken: string, refreshToken: string|null, expiresAt: number}>}
 * @throws {HttpError} when the login or code exchange fails
 */
async function getBrowserToken(opts) {
  const base = `${opts.issuer}/protocol/openid-connect`;
  const redirectUri = `http://localhost:${opts.port}/callback`;
  const state = randomBytes(24).toString('base64url');
  const verifier = randomBytes(32).toString('base64url');
  const challenge = createHash('sha256').update(verifier).digest('base64url');

  const loginUrl = `${base}/auth?` + new URLSearchParams({
    response_type: 'code',
    client_id: opts.clientId,
    redirect_uri: redirectUri,
    scope: 'openid',
    state,
    code_challenge: challenge,
    code_challenge_method: 'S256'
  });

  log('auth', `client=${opts.clientId} redirect_uri=${redirectUri}`);
  const code = await waitForCallback({
    port: opts.port,
    state,
    timeoutMs: opts.loginTimeout * 60000,
    onListening: () => {
      log('auth', `listening on 127.0.0.1:${opts.port} for the login callback`);
      console.log('');
      console.log('  Log in at:');
      console.log(`    ${loginUrl}`);
      console.log('');
      if (opts.browser) openBrowser(loginUrl);
      log('auth', `waiting for login (timeout ${opts.loginTimeout}m)...`);
    }
  });

  log('auth', `POST ${base}/token (authorization_code)`);
  const { res, body } = await postForm(`${base}/token`, {
    ...clientFields(opts),
    grant_type: 'authorization_code',
    code,
    redirect_uri: redirectUri,
    code_verifier: verifier
  });
  log('auth', `token exchange ${res.status}`);
  if (!res.ok || !body?.access_token) {
    const hint = body?.error === 'unauthorized_client' ? `; check the secret for client ${opts.clientId}` : '';
    throw new HttpError(`code exchange failed${hint}`, { status: res.status, body });
  }
  logClaims(body.access_token, opts);
  return toSession(body);
}

/**
 * Returns a valid access token, refreshing it when it's about to expire so
 * long runs don't fail polling with an expired X-User-Token.
 *
 * @param {Object} session - getBrowserToken() result, updated in place
 * @param {Object} opts - cli options
 * @returns {Promise<string>}
 */
async function accessToken(session, opts) {
  if (Date.now() < session.expiresAt - 30000) return session.accessToken;
  if (!session.refreshToken) {
    log('auth', 'WARNING: access token is expiring and there is no refresh token');
    return session.accessToken;
  }
  log('auth', 'refreshing access token');
  const { res, body } = await postForm(`${opts.issuer}/protocol/openid-connect/token`, {
    ...clientFields(opts),
    grant_type: 'refresh_token',
    refresh_token: session.refreshToken
  });
  if (!res.ok || !body.access_token) throw new HttpError('token refresh failed', { status: res.status, body });
  Object.assign(session, toSession(body));
  log('auth', `refreshed, expires in ${duration((session.expiresAt - Date.now()) / 1000)}`);
  return session.accessToken;
}

/**
 * Calls the bridge REST API as the logged in user, logging the request and
 * throwing with the response body on any non-2xx status.
 *
 * @param {string} apiPath - path under the bridge url, e.g. /api/remediations
 * @param {Object} opts
 * @param {Object} opts.cli - cli options
 * @param {Object} opts.session - auth session
 * @param {string} [opts.tag='api'] - log tag
 * @param {string} [opts.method='GET']
 * @param {any} [opts.body] - fetch body
 * @param {boolean} [opts.quiet] - skip the request log line
 * @returns {Promise<Response>} the (ok) response, body unread
 */
async function bridgeFetch(apiPath, opts) {
  const method = opts.method || 'GET';
  const tag = opts.tag || 'api';
  const headers = {
    Authorization: `Bearer ${opts.cli.apiKey}`,
    'X-User-Token': await accessToken(opts.session, opts.cli)
  };
  const started = Date.now();
  const res = await fetch(opts.cli.url + apiPath, { method, headers, body: opts.body });
  if (!opts.quiet || !res.ok) log(tag, `${method} ${apiPath} ${res.status} (${Date.now() - started}ms)`);
  if (!res.ok) {
    throw new HttpError(`${method} ${apiPath} failed with ${res.status}`, { status: res.status, body: await readBody(res) });
  }
  return res;
}

/**
 * Uploads a PDF for remediation.
 *
 * @param {string} file - local pdf path
 * @param {Object} opts
 * @param {Object} opts.cli - cli options
 * @param {Object} opts.session - auth session
 * @returns {Promise<Object>} the new request's status
 */
async function uploadPdf(file, opts) {
  const { cli } = opts;
  const bytes = await readFile(file);
  const magic = bytes.subarray(0, 5).toString('latin1');
  log('upload', `${file} (${bytes.length} bytes, header ${JSON.stringify(magic)}${magic === '%PDF-' ? '' : ' -- NOT A PDF'})`);

  const form = new FormData();
  form.append('file', new Blob([bytes], { type: 'application/pdf' }), path.basename(file));
  if (cli.context) form.append('context', cli.context);
  if (cli.docLang) form.append('docLang', cli.docLang);
  if (cli.altText === false) form.append('altText', 'false');
  log('upload', `fields: context=${cli.context || '-'} docLang=${cli.docLang || '(default)'} altText=${cli.altText !== false}`);

  const res = await bridgeFetch('/api/remediations', { ...opts, tag: 'upload', method: 'POST', body: form });
  const desc = await res.json();
  log('upload', `request ${desc.id} status=${desc.status}`);
  for (const item of desc.items) log('upload', `  item ${item.item} "${item.name}" run=${item.runId || '-'} status=${item.status}`);
  log('upload', `folder: ${desc.links?.folder}`);
  if (cli.verbose) dump('upload', 'response', desc);
  return desc;
}

/**
 * One line per item, used to detect and print progress changes.
 *
 * @param {Object} desc - status response
 * @returns {string[]}
 */
function itemLines(desc) {
  return desc.items.map(i => `"${i.name}" status=${i.status} done=${i.done} ok=${i.ok}${i.errors.length ? ` errors=${i.errors.length}` : ''}`);
}

/**
 * Polls a request until every run has finished or the timeout passes.
 *
 * @param {string} id - request id
 * @param {Object} opts
 * @param {Object} opts.cli - cli options
 * @param {Object} opts.session - auth session
 * @returns {Promise<Object>} the last status response
 * @throws {Error} on timeout
 */
async function pollStatus(id, opts) {
  const { cli } = opts;
  const started = Date.now();
  const deadline = started + cli.timeout * 60000;
  let last = null;
  let ticks = 0;
  log('poll', `polling every ${cli.interval}s, timeout ${cli.timeout}m`);

  while (true) {
    const res = await bridgeFetch(`/api/remediations/${encodeURIComponent(id)}`, { ...opts, tag: 'poll', quiet: true });
    const desc = await res.json();
    ticks++;
    const elapsed = duration((Date.now() - started) / 1000);
    const lines = itemLines(desc);
    const state = JSON.stringify([desc.status, lines]);
    const changed = state !== last;

    log('poll', `#${ticks} +${elapsed} overall=${desc.status} done=${desc.done}${changed ? ' (changed)' : ''}`);
    if (changed || cli.verbose) for (const line of lines) log('poll', `  ${line}`);
    if ((changed && ticks > 1) || cli.verbose) dump('poll', 'status', desc);
    last = state;

    if (desc.done) return desc;
    if (Date.now() > deadline) {
      dump('poll', 'last status', desc);
      throw new Error(`timed out after ${cli.timeout}m with status ${desc.status}`);
    }
    await sleep(cli.interval * 1000);
  }
}

/**
 * Prints the final state of a request.
 *
 * @param {Object} desc - final status response
 */
function reportFinal(desc) {
  console.log('');
  log('report', `request   ${desc.id}`);
  log('report', `status    ${desc.status}`);
  log('report', `requested ${desc.requestedAt}  expires ${desc.expiresAt}`);
  log('report', `folder    ${desc.links?.folder}`);
  log('report', `results   ${desc.links?.results}`);
  for (const i of desc.items) {
    log('report', `- ${i.name} (item ${i.item})`);
    log('report', `    status=${i.status} ok=${i.ok} compliant=${i.compliant} mode=${i.mode ?? '-'}`);
    log('report', `    rules passed=${i.passedRules ?? '-'} failed=${i.failedRules ?? '-'}`);
    if (i.fontsNotEmbedded.length) log('report', `    fonts not embedded: ${i.fontsNotEmbedded.join(', ')}`);
    for (const e of i.errors) log('report', `    error: ${e}`);
    if (i.path) log('report', `    output: ${i.path}`);
    log('report', `    run: ${i.run || '-'}`);
  }
  console.log('');
}

/**
 * Writes a file without ever replacing an existing one: name.pdf, then
 * name-1.pdf, name-2.pdf, ...
 *
 * @param {string} dir - target directory
 * @param {string} name - preferred file name
 * @param {Buffer} bytes - content
 * @param {Object} [opts={}]
 * @param {string} [opts.avoid] - an absolute path never to write to (the original)
 * @returns {Promise<string>} the absolute path written
 */
async function writeUnique(dir, name, bytes, opts = {}) {
  const ext = path.extname(name);
  const stem = name.slice(0, name.length - ext.length);
  for (let n = 0; n < 1000; n++) {
    const target = path.resolve(dir, n ? `${stem}-${n}${ext}` : name);
    if (target === opts.avoid) continue;
    try {
      await writeFile(target, bytes, { flag: 'wx' });
      return target;
    } catch (e) {
      if (e.code !== 'EEXIST') throw e;
    }
  }
  throw new Error(`could not find a free file name for ${name} in ${dir}`);
}

/**
 * Downloads every remediated PDF next to the original.
 *
 * @param {Object} desc - final status response
 * @param {string} pdfPath - the original pdf
 * @param {Object} opts
 * @param {Object} opts.cli - cli options
 * @param {Object} opts.session - auth session
 * @returns {Promise<number>} number of failed downloads
 */
async function downloadResults(desc, pdfPath, opts) {
  const original = path.resolve(pdfPath);
  const dir = path.dirname(original);
  let failed = 0;
  for (const item of desc.items) {
    if (!item.download) {
      log('download', `skip "${item.name}": no output (status ${item.status})`);
      failed++;
      continue;
    }
    try {
      const res = await bridgeFetch(item.download, { ...opts, tag: 'download' });
      log('download', `content-type=${res.headers.get('content-type')} disposition=${res.headers.get('content-disposition')}`);
      const bytes = Buffer.from(await res.arrayBuffer());
      const magic = bytes.subarray(0, 5).toString('latin1');
      log('download', `${bytes.length} bytes, header ${JSON.stringify(magic)}${magic === '%PDF-' ? '' : ' -- NOT A PDF'}`);
      const target = await writeUnique(dir, item.downloadName, bytes, { avoid: original });
      log('download', `saved ${target}`);
    } catch (e) {
      failed++;
      log('download', `FAILED "${item.name}": ${e.message}`);
      if (e.body !== undefined) dump('download', 'response body', e.body);
    }
  }
  return failed;
}

const program = new Command();

program
  .name('remediation-e2e')
  .description('Manual end-to-end test: log in, upload a PDF, follow the run, download the result')
  .argument('<pdf>', 'PDF to remediate; the result is saved next to it')
  .option('--url <url>', 'bridge base url', process.env.BRIDGE_URL || 'http://localhost:3002')
  .option('--api-key <key>', 'bridge REST client key', process.env.BRIDGE_API_KEY || 'dev')
  .option('--issuer <url>', 'keycloak realm issuer url',
    process.env.KEYCLOAK_ISSUER || 'https://auth.library.ucdavis.edu/realms/internal')
  .option('--client-id <id>', 'keycloak client to log in with', process.env.KEYCLOAK_CLIENT_ID || 'samwise')
  .option('--client-secret <secret>', 'keycloak client secret (required; prefer the KEYCLOAK_CLIENT_SECRET env var)',
    process.env.KEYCLOAK_CLIENT_SECRET)
  .option('--port <port>', 'localhost port for the login callback; http://localhost:<port>/* must be a valid redirect uri',
    v => parseInt(v, 10), parseInt(process.env.KEYCLOAK_REDIRECT_PORT || '8765', 10))
  .option('--no-browser', 'print the login url instead of opening a browser')
  .option('--login-timeout <min>', 'minutes to wait for the browser login', v => parseInt(v, 10), 5)
  .option('--context <text>', 'upload context', 'e2e-script')
  .option('--doc-lang <lang>', 'document language (BCP-47); bridge default when unset')
  .option('--no-alt-text', 'skip alt text generation')
  .option('--interval <sec>', 'seconds between status polls', v => parseInt(v, 10), 5)
  .option('--timeout <min>', 'give up after this many minutes', v => parseInt(v, 10), 30)
  .option('--verbose', 'dump full JSON on every step', false)
  .action(async (pdf, cli) => {
    cli.url = cli.url.replace(/\/+$/, '');
    cli.issuer = cli.issuer.replace(/\/+$/, '');
    log('setup', `bridge=${cli.url} issuer=${cli.issuer} client=${cli.clientId} port=${cli.port} pdf=${path.resolve(pdf)}`);
    if (!cli.clientSecret) {
      log('error', `KEYCLOAK_CLIENT_SECRET is not set; export the secret for client ${cli.clientId} (or pass --client-secret)`);
      process.exitCode = 1;
      return;
    }
    log('setup', `client secret set (${cli.clientSecret.length} chars, from ${process.env.KEYCLOAK_CLIENT_SECRET ? 'KEYCLOAK_CLIENT_SECRET' : '--client-secret'})`);
    const started = Date.now();
    try {
      await readFile(pdf).catch(e => { throw new Error(`can't read ${pdf}: ${e.message}`); });
      await checkHealth(cli);
      await checkApiKey(cli);
      const session = await getBrowserToken(cli);
      const opts = { cli, session };
      const created = await uploadPdf(pdf, opts);
      const desc = await pollStatus(created.id, opts);
      reportFinal(desc);
      const failed = await downloadResults(desc, pdf, opts);

      const ok = desc.status === 'SUCCESS' && failed === 0;
      log('done', `${ok ? 'PASS' : 'FAIL'} status=${desc.status} downloadFailures=${failed} in ${duration((Date.now() - started) / 1000)}`);
      if (!ok) process.exitCode = 1;
    } catch (e) {
      log('error', e.message);
      if (e.body !== undefined) dump('error', `response body (${e.status})`, e.body);
      else if (cli.verbose && !(e instanceof HttpError)) console.error(e.stack);
      process.exitCode = 1;
    }
  });

await program.parseAsync(process.argv);
