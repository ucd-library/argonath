import { test, describe } from 'node:test';
import assert from 'node:assert/strict';
import { createCaskClient, CaskError } from '../src/lib/cask.js';
import { createDagsterClient } from '../src/lib/dagster.js';
import { testConfig } from './helpers/fakes.js';

/**
 * A fetch stub that records calls and answers from a handler.
 *
 * @param {Function} handler - (url, init) => Response
 * @returns {Function} fetch, with .calls
 */
function stubFetch(handler) {
  const fn = async (url, init = {}) => {
    fn.calls.push({ url: String(url), init });
    return handler(String(url), init);
  };
  fn.calls = [];
  return fn;
}

describe('cask client', () => {
  test('sends the trusted user header and encodes paths', async () => {
    const fetch = stubFetch(() => new Response('{}', { status: 201 }));
    const cask = createCaskClient(testConfig({ CASK_API_URL: 'http://cask:3001/cask/api' }), { fetch });
    await cask.write('/workspace/jdoe/r/source/a b.pdf', Buffer.from('%PDF-'), { mimeType: 'application/pdf', metadata: { x: 1 } });
    const { url, init } = fetch.calls[0];
    assert.equal(init.method, 'POST');
    assert.equal(init.headers['x-anduin-user'], '{"username":"bridge"}');
    assert.ok(url.startsWith('http://cask:3001/cask/api/fs/workspace/jdoe/r/source/a%20b.pdf?'));
    assert.equal(new URL(url).searchParams.get('metadata'), '{"x":1}');
  });

  test('mkdir tolerates an existing directory, other errors throw', async () => {
    const cask = createCaskClient(testConfig(), { fetch: stubFetch(() => new Response('dup', { status: 409 })) });
    await cask.mkdir('/workspace/jdoe/r');
    await assert.rejects(cask.write('/x', 'y'), CaskError);
  });

  test('grant posts a user principal', async () => {
    const fetch = stubFetch(() => new Response('{}', { status: 200 }));
    await createCaskClient(testConfig(), { fetch }).grant('/workspace/jdoe/r', 'jdoe');
    assert.match(fetch.calls[0].url, /\/acl\/directory\/workspace\/jdoe\/r\/permissions$/);
    assert.deepEqual(JSON.parse(fetch.calls[0].init.body), { principal: 'jdoe', principalType: 'user', permission: 'read' });
  });

  test('readAs sends the given user instead of the service user', async () => {
    const fetch = stubFetch(() => new Response('%PDF-', { status: 200 }));
    await createCaskClient(testConfig(), { fetch }).readAs('/workspace/jdoe/a.pdf', 'jdoe');
    assert.equal(fetch.calls[0].init.headers['x-anduin-user'], '{"username":"jdoe"}');
  });

  test('readJson returns null for a missing file', async () => {
    const cask = createCaskClient(testConfig(), { fetch: stubFetch(() => new Response('', { status: 404 })) });
    assert.equal(await cask.readJson('/nope.json'), null);
  });

  test('removeDir deletes recursively', async () => {
    const fetch = stubFetch(() => new Response('{}', { status: 200 }));
    await createCaskClient(testConfig(), { fetch }).removeDir('/workspace/jdoe/r');
    const url = new URL(fetch.calls[0].url);
    assert.equal(fetch.calls[0].init.method, 'DELETE');
    assert.equal(url.searchParams.get('directory'), 'true');
  });
});

describe('dagster client', () => {
  test('launchRun sends the selector, config and tags', async () => {
    const fetch = stubFetch(() => Response.json({ data: { launchRun: { __typename: 'LaunchRunSuccess', run: { runId: 'r1', status: 'QUEUED' } } } }));
    const dagster = createDagsterClient(testConfig({ DAGSTER_URL: 'http://dagster-ui:3000/dagster/' }), { fetch });
    const run = await dagster.launchRun('workspace_process', {
      config: { ops: {} }, tags: { 'remediation/user': 'jdoe' }, partitionKey: 'workspace/jdoe/r'
    });
    assert.deepEqual(run, { runId: 'r1', status: 'QUEUED' });
    assert.equal(fetch.calls[0].url, 'http://dagster-ui:3000/dagster/graphql');
    const { variables } = JSON.parse(fetch.calls[0].init.body);
    assert.deepEqual(variables.executionParams.selector, {
      repositoryLocationName: 'defs.py', repositoryName: '__repository__', jobName: 'workspace_process'
    });
    assert.deepEqual(variables.executionParams.executionMetadata.tags, [
      { key: 'remediation/user', value: 'jdoe' },
      { key: 'dagster/partition', value: 'workspace/jdoe/r' }
    ]);
  });

  test('launchRun surfaces config errors', async () => {
    const fetch = stubFetch(() => Response.json({ data: { launchRun: { __typename: 'RunConfigValidationInvalid', errors: [{ message: 'bad field' }] } } }));
    await assert.rejects(createDagsterClient(testConfig(), { fetch }).launchRun('j'), /bad field/);
  });

  test('getRun flattens tags and returns null when missing', async () => {
    let fetch = stubFetch(() => Response.json({ data: { runOrError: {
      __typename: 'Run', runId: 'r1', jobName: 'j', status: 'STARTED', startTime: 1, endTime: null,
      tags: [{ key: 'remediation/user', value: 'jdoe' }]
    } } }));
    const run = await createDagsterClient(testConfig(), { fetch }).getRun('r1');
    assert.equal(run.tags['remediation/user'], 'jdoe');

    fetch = stubFetch(() => Response.json({ data: { runOrError: { __typename: 'RunNotFoundError', message: 'nope' } } }));
    assert.equal(await createDagsterClient(testConfig(), { fetch }).getRun('r2'), null);
  });
});
