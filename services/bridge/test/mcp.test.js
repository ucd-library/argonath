import { test, describe, before, after } from 'node:test';
import assert from 'node:assert/strict';
import { Client } from '@modelcontextprotocol/sdk/client/index.js';
import { StreamableHTTPClientTransport } from '@modelcontextprotocol/sdk/client/streamableHttp.js';
import { createApp } from '../src/app.js';
import { testConfig, fakeCask, fakeDagster, fakeUsers, pdfBytes } from './helpers/fakes.js';

const NOW = new Date('2026-11-17T20:15:30Z');
let server, base, cask, dagster, fetched, clock;

/**
 * Connects an MCP client as a user.
 *
 * @param {string|null} [user='jdoe'] - bearer token (the fake resolver uses it as the username)
 * @returns {Promise<Client>}
 */
async function connect(user = 'jdoe') {
  const headers = user ? { Authorization: `Bearer ${user}` } : {};
  const transport = new StreamableHTTPClientTransport(new URL(`${base}/mcp`), { requestInit: { headers } });
  const client = new Client({ name: 'test', version: '0.0.0' });
  await client.connect(transport);
  return client;
}

/**
 * Parses a JSON text tool result.
 *
 * @param {Object} result - callTool() result
 * @returns {*}
 */
function json(result) {
  assert.ok(!result.isError, result.content?.[0]?.text);
  return JSON.parse(result.content[0].text);
}

describe('mcp', () => {
  before(async () => {
    cask = fakeCask();
    dagster = fakeDagster();
    fetched = [];
    clock = { now: NOW };
    const app = createApp(testConfig({ MCP_FETCH_HOSTS: 'files.example.edu' }), {
      cask, dagster, users: fakeUsers(), now: () => clock.now, random: () => 0.5,
      fetch: async url => {
        fetched.push(String(url));
        return new Response(pdfBytes('remote'), { status: 200 });
      }
    });
    await new Promise(resolve => { server = app.listen(0, resolve); });
    base = `http://127.0.0.1:${server.address().port}`;
  });

  after(() => server.close());

  test('rejects a call without a user token', async () => {
    await assert.rejects(connect(null), /401|token/i);
  });

  test('lists the tools', async () => {
    const client = await connect();
    const { tools } = await client.listTools();
    assert.deepEqual(tools.map(t => t.name).sort(), [
      'download_remediated_pdf', 'get_remediation', 'list_remediations', 'remediate_pdf', 'set_remediation_retention'
    ]);
    await client.close();
  });

  let id;
  test('remediates a base64 PDF and a cask PDF the user can read', async () => {
    await cask.write('/workspace/jdoe/box/source/scan.pdf', pdfBytes('scan'));
    cask.readable.set('/workspace/jdoe/box/source/scan.pdf', new Set(['jdoe']));

    const client = await connect();
    const started = json(await client.callTool({ name: 'remediate_pdf', arguments: {
      sources: [
        { pdf_base64: pdfBytes('b64').toString('base64'), filename: 'Upload.pdf' },
        { cask_path: 'cask:/workspace/jdoe/box/source/scan.pdf' }
      ],
      context: 'ticket-42'
    } }));
    id = started.id;
    assert.equal(started.status, 'QUEUED');
    assert.equal(started.client, 'mcp');
    assert.deepEqual(started.items.map(i => i.item), ['upload', 'scan']);

    assert.equal(dagster.launches.length, 2);
    assert.equal(dagster.launches[0].tags['remediation/client'], 'mcp');
    assert.equal(dagster.launches[1].config.ops.remediate_pdf.config.input, `cask:/workspace/jdoe/${id}/input/scan.pdf`);
    assert.equal(json(await client.callTool({ name: 'get_remediation', arguments: { id } })).status, 'QUEUED');
    await client.close();
  });

  test('refuses cask paths the user can not read and URLs off the allowlist', async () => {
    await cask.write('/workspace/other/secret.pdf', pdfBytes());
    const client = await connect();
    let result = await client.callTool({ name: 'remediate_pdf', arguments: { sources: [{ cask_path: '/workspace/other/secret.pdf' }] } });
    assert.ok(result.isError);
    assert.match(result.content[0].text, /can't read/);

    result = await client.callTool({ name: 'remediate_pdf', arguments: { sources: [{ url: 'https://evil.example.com/a.pdf' }] } });
    assert.ok(result.isError);
    result = await client.callTool({ name: 'remediate_pdf', arguments: { sources: [{ url: 'http://files.example.edu/a.pdf' }] } });
    assert.ok(result.isError);
    assert.equal(fetched.length, 0);

    clock.now = new Date('2026-11-17T21:00:00Z');
    result = await client.callTool({ name: 'remediate_pdf', arguments: { sources: [{ url: 'https://files.example.edu/docs/Remote.pdf' }] } });
    assert.equal(json(result).items[0].name, 'Remote.pdf');
    assert.deepEqual(fetched, ['https://files.example.edu/docs/Remote.pdf']);
    await client.close();
  });

  test('downloads a finished PDF as an embedded resource', async () => {
    await cask.write(`/workspace/jdoe/${id}/output/upload.pdf`, pdfBytes('tagged'));
    const client = await connect();
    const result = await client.callTool({ name: 'download_remediated_pdf', arguments: { id, item: 'upload' } });
    const resource = result.content.find(c => c.type === 'resource').resource;
    assert.equal(resource.mimeType, 'application/pdf');
    assert.match(Buffer.from(resource.blob, 'base64').toString(), /tagged/);

    const other = await connect('mallory');
    assert.ok((await other.callTool({ name: 'get_remediation', arguments: { id } })).isError);
    await client.close();
    await other.close();
  });

  test('lists and changes retention', async () => {
    const client = await connect();
    const list = json(await client.callTool({ name: 'list_remediations', arguments: {} }));
    assert.ok(list.some(r => r.id === id && r.context === 'ticket-42'));
    const kept = json(await client.callTool({ name: 'set_remediation_retention', arguments: { id, days: 3 } }));
    assert.equal(kept.days, 3);
    await client.close();
  });
});
