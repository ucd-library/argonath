import { test, describe, before, after } from 'node:test';
import assert from 'node:assert/strict';
import { createApp } from '../src/app.js';
import { overallStatus } from '../src/lib/remediation.js';
import { testConfig, fakeCask, fakeDagster, fakeUsers, pdfBytes } from './helpers/fakes.js';

const NOW = new Date('2026-11-17T20:15:30Z');
const ID = 'remediation-20261117T201530-iiii';
const FOLDER = `/workspace/jdoe/${ID}`;
let server, base, cask, dagster, clock, services;

/**
 * Calls the API as a user.
 *
 * @param {string} path
 * @param {Object} [opts={}] - fetch opts, plus user (username) and key
 * @returns {Promise<Response>}
 */
function call(path, opts = {}) {
  const headers = { Authorization: `Bearer ${opts.key ?? 'test-key'}`, ...(opts.headers || {}) };
  if (opts.user !== null) headers['X-User-Token'] = opts.user || 'jdoe';
  return fetch(base + path, { ...opts, headers });
}

/**
 * Uploads PDFs for remediation.
 *
 * @param {Object} [opts={}]
 * @returns {Promise<Response>}
 */
function upload(opts = {}) {
  const form = new FormData();
  for (const [name, body] of opts.files || [['Annual Report.pdf', pdfBytes()]]) {
    form.append('file', new Blob([body], { type: 'application/pdf' }), name);
  }
  form.append('context', opts.context || 'chat-1');
  form.append('metadata', opts.metadata || JSON.stringify({ messageId: 'msg-1' }));
  form.append('sourceIds', JSON.stringify(['owui-file-1', 'owui-file-2']));
  if (opts.docLang) form.append('docLang', opts.docLang);
  return call('/api/remediations', { method: 'POST', body: form, user: opts.user });
}

/**
 * Patches a request's retention.
 *
 * @param {string} id
 * @param {number} days
 * @returns {Promise<Response>}
 */
function retain(id, days) {
  return call(`/api/remediations/${id}`, {
    method: 'PATCH', body: JSON.stringify({ days }), headers: { 'Content-Type': 'application/json' }
  });
}

/**
 * Finishes a fake run, optionally with a remediation/result tag.
 *
 * @param {string} runId
 * @param {string} status
 * @param {Object} [result]
 */
function finish(runId, status, result) {
  const run = dagster.runs.get(runId);
  run.status = status;
  if (result) run.tags['remediation/result'] = JSON.stringify(result);
}

describe('overallStatus', () => {
  test('combines per-file run statuses', () => {
    assert.equal(overallStatus(['QUEUED', 'QUEUED']), 'QUEUED');
    assert.equal(overallStatus(['QUEUED', 'STARTED']), 'STARTED');
    assert.equal(overallStatus(['SUCCESS', 'QUEUED']), 'STARTED');
    assert.equal(overallStatus(['SUCCESS', 'SUCCESS']), 'SUCCESS');
    assert.equal(overallStatus(['SUCCESS', 'FAILURE']), 'FAILURE');
    assert.equal(overallStatus(['SUCCESS', 'CANCELED']), 'CANCELED');
  });
});

describe('remediations api', () => {
  before(async () => {
    cask = fakeCask();
    dagster = fakeDagster();
    clock = { now: NOW };
    const app = createApp(testConfig({ MCP_ENABLED: 'false' }), {
      cask, dagster, users: fakeUsers(), now: () => clock.now, random: () => 0.5
    });
    services = app.locals.services;
    await new Promise(resolve => { server = app.listen(0, resolve); });
    base = `http://127.0.0.1:${server.address().port}`;
  });

  after(() => server.close());

  test('rejects a bad api key and a missing user', async () => {
    assert.equal((await call(`/api/remediations/${ID}`, { key: 'nope' })).status, 401);
    assert.equal((await call(`/api/remediations/${ID}`, { user: null })).status, 401);
  });

  test('rejects a non-PDF, a bad language and bad metadata', async () => {
    assert.equal((await upload({ files: [['notes.txt', Buffer.from('hello')]] })).status, 400);
    assert.equal((await upload({ docLang: 'en US; rm -rf' })).status, 400);
    assert.equal((await upload({ metadata: '[1,2]' })).status, 400);
    assert.equal((await upload({ metadata: 'not json' })).status, 400);
    assert.equal(dagster.launches.length, 0);
  });

  test('stages the PDFs and launches one run per PDF straight away', async () => {
    const res = await upload({ files: [['Annual Report.pdf', pdfBytes()], ['Budget.pdf', pdfBytes('b')]] });
    assert.equal(res.status, 201);
    const body = await res.json();
    assert.equal(body.id, ID);
    assert.equal(body.status, 'QUEUED');
    assert.equal(body.client, 'samwise');
    assert.equal(body.context, 'chat-1');
    assert.equal(body.expiresAt, '2026-11-24T20:15:30.000Z');
    assert.deepEqual(body.items.map(i => [i.item, i.runId, i.status]), [
      ['annual-report', 'run-00000001', 'QUEUED'], ['budget', 'run-00000002', 'QUEUED']
    ]);

    const pdf = cask.files.get(`${FOLDER}/input/annual-report.pdf`);
    assert.equal(pdf.metadata.remediation.context, 'chat-1');
    assert.equal(pdf.metadata.remediation.originalName, 'Annual Report.pdf');
    assert.equal(pdf.metadata.remediation.sourceId, 'owui-file-1');
    assert.deepEqual(cask.grants, [{ path: FOLDER, username: 'jdoe', permission: 'read' }]);

    const launch = dagster.launches[0];
    assert.equal(launch.jobName, 'workspace_pdf_remediation');
    assert.equal(launch.partitionKey, undefined);
    assert.deepEqual(launch.config.ops.remediate_pdf.config, {
      input: `cask:${FOLDER}/input/annual-report.pdf`,
      output: `cask:${FOLDER}/output/annual-report.pdf`,
      doc_lang: 'en-US',
      alt_text: true
    });
    assert.deepEqual(launch.tags, {
      'remediation/user': 'jdoe', 'remediation/client': 'samwise', 'remediation/request': FOLDER,
      'remediation/item': 'annual-report', 'remediation/context': 'chat-1'
    });

    const request = JSON.parse(cask.files.get(`${FOLDER}/request.json`).body);
    assert.deepEqual(request.files.map(f => f.runId), ['run-00000001', 'run-00000002']);
    assert.deepEqual(request.metadata, { messageId: 'msg-1' });
  });

  test('a request still running can not be deleted', async () => {
    assert.equal((await call(`/api/remediations/${ID}`, { method: 'DELETE' })).status, 409);
  });

  test('reports each run and its veraPDF result', async () => {
    dagster.runs.get('run-00000001').status = 'STARTED';
    let body = await (await call(`/api/remediations/${ID}`)).json();
    assert.equal(body.status, 'STARTED');
    assert.equal(body.done, false);
    assert.equal(body.items[0].ok, null);
    assert.equal(body.items[0].run, 'https://dagster.test/runs/run-00000001');

    await cask.write(`${FOLDER}/output/annual-report.pdf`, pdfBytes('tagged'));
    finish('run-00000001', 'SUCCESS', { status: 'success', compliant: true, passed_rules: 106, failed_rules: 0, mode: 'inplace' });
    finish('run-00000002', 'FAILURE');
    body = await (await call(`/api/remediations/${ID}`)).json();
    assert.equal(body.status, 'FAILURE');
    assert.equal(body.done, true);
    const [good, bad] = body.items;
    assert.equal(good.ok, true);
    assert.equal(good.compliant, true);
    assert.equal(good.passedRules, 106);
    assert.equal(good.mode, 'inplace');
    assert.equal(good.download, `/api/remediations/${ID}/files/annual-report`);
    assert.equal(bad.ok, false);
    assert.equal(bad.download, null);
    assert.match(bad.errors[0], /failure/);
  });

  test('downloads the tagged PDF', async () => {
    const res = await call(`/api/remediations/${ID}/files/annual-report`);
    assert.equal(res.status, 200);
    assert.match(res.headers.get('content-disposition'), /Annual Report-accessible\.pdf/);
    assert.match(await res.text(), /tagged/);
    assert.equal((await call(`/api/remediations/${ID}/files/budget`)).status, 404);
  });

  test('another user can not see the request', async () => {
    assert.equal((await call(`/api/remediations/${ID}`, { user: 'mallory' })).status, 404);
    assert.equal((await call(`/api/remediations/${ID}/files/annual-report`, { user: 'mallory' })).status, 404);
  });

  test('lists the caller\'s requests', async () => {
    const body = await (await call('/api/remediations')).json();
    assert.equal(body.requests.length, 1);
    assert.equal(body.requests[0].id, ID);
    assert.deepEqual(body.requests[0].files, ['Annual Report.pdf', 'Budget.pdf']);
    assert.deepEqual((await (await call('/api/remediations', { user: 'mallory' })).json()).requests, []);
  });

  test('retention is capped, 0 deletes', async () => {
    let body = await (await retain(ID, 90)).json();
    assert.equal(body.days, 30);
    assert.equal(body.expiresAt, '2026-12-17T20:15:30.000Z');

    body = await (await retain(ID, 0)).json();
    assert.equal(body.deleted, true);
    assert.ok(![...cask.files.keys()].some(k => k.startsWith(FOLDER)));
    assert.equal((await call(`/api/remediations/${ID}`)).status, 404);
  });

  test('a launch failure is a 502 and leaves a deletable request', async () => {
    clock.now = new Date('2026-11-18T10:00:00Z');
    dagster.failLaunches = true;
    const res = await upload();
    dagster.failLaunches = false;
    assert.equal(res.status, 502);
    assert.match((await res.json()).error, /dagster is down/);

    const id = 'remediation-20261118T100000-iiii';
    const body = await (await call(`/api/remediations/${id}`)).json();
    assert.equal(body.status, 'FAILURE');
    assert.match(body.items[0].errors[0], /could not start: dagster is down/);
    assert.equal((await call(`/api/remediations/${id}`, { method: 'DELETE' })).status, 200);
  });

  test('cleanup deletes expired requests and keeps running ones', async () => {
    clock.now = new Date('2026-11-20T00:00:00Z');
    const running = await (await upload({ user: 'asmith' })).json();
    clock.now = new Date('2026-11-20T01:00:00Z');
    const finished = await (await upload({ user: 'asmith' })).json();
    finish(finished.items[0].runId, 'SUCCESS');

    clock.now = new Date('2027-01-01T00:00:00Z');
    const dry = await services.remediations.cleanup({ dryRun: true });
    assert.deepEqual(dry.deleted, [`/workspace/asmith/${finished.id}`]);
    assert.ok(cask.files.has(`/workspace/asmith/${finished.id}/request.json`));

    const summary = await services.remediations.cleanup();
    assert.deepEqual(summary.deleted, [`/workspace/asmith/${finished.id}`]);
    assert.ok(!cask.files.has(`/workspace/asmith/${finished.id}/request.json`));
    assert.ok(cask.files.has(`/workspace/asmith/${running.id}/request.json`));
  });
});
