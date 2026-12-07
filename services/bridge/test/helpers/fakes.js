import { loadConfig } from '../../src/lib/config.js';

/**
 * Test config.
 *
 * @param {Object} [env={}] - env overrides
 * @returns {Object}
 */
export function testConfig(env = {}) {
  return loadConfig({ env: { API_KEYS: 'samwise=test-key', KEYCLOAK_CLIENT_IDS: 'samwise', ...env } });
}

/**
 * In-memory CaskFS with the same interface as createCaskClient().
 *
 * @returns {Object} fake client, plus files (Map path -> {body, metadata}), grants,
 *   and readable (Map path -> Set of usernames readAs() allows)
 */
export function fakeCask() {
  const files = new Map();
  const dirs = new Set();
  const grants = [];
  const lineage = [];
  const readable = new Map();

  /**
   * Adds a path's parent directories.
   * @param {string} path
   */
  function addParents(path) {
    const parts = path.split('/').filter(Boolean);
    for (let i = 1; i < parts.length; i++) dirs.add('/' + parts.slice(0, i).join('/'));
  }

  return {
    files, dirs, grants, lineage, readable,
    async mkdir(path) { addParents(path + '/x'); },
    async write(path, body, opts = {}) {
      if (files.has(path) && !opts.replace) {
        const e = new Error('exists'); e.status = 409; throw e;
      }
      addParents(path);
      files.set(path, { body: Buffer.isBuffer(body) ? body : Buffer.from(body), metadata: opts.metadata });
      return {};
    },
    async writeJson(path, data, opts = {}) { return this.write(path, JSON.stringify(data), opts); },
    async read(path) {
      const f = files.get(path);
      if (!f) { const e = new Error('missing'); e.status = 404; throw e; }
      return new Response(f.body, { headers: { 'content-length': String(f.body.length) } });
    },
    async readAs(path, username) {
      if (!files.has(path)) { const e = new Error('missing'); e.status = 404; throw e; }
      if (!readable.get(path)?.has(username)) { const e = new Error('forbidden'); e.status = 403; throw e; }
      return this.read(path);
    },
    async readJson(path) {
      const f = files.get(path);
      return f ? JSON.parse(f.body.toString()) : null;
    },
    async exists(path) { return files.has(path); },
    async ls(path) {
      if (!dirs.has(path)) return null;
      const prefix = path + '/';
      const directories = [...dirs].filter(d => d.startsWith(prefix) && !d.slice(prefix.length).includes('/'))
        .map(d => ({ name: d.slice(prefix.length), fullname: d }));
      const fileRows = [...files.keys()].filter(f => f.startsWith(prefix) && !f.slice(prefix.length).includes('/'))
        .map(f => ({ filename: f.slice(prefix.length), filepath: f }));
      return { files: fileRows, directories };
    },
    async removeDir(path) {
      for (const f of [...files.keys()]) if (f.startsWith(path + '/')) files.delete(f);
      for (const d of [...dirs]) if (d === path || d.startsWith(path + '/')) dirs.delete(d);
    },
    async grant(path, username, opts = {}) { grants.push({ path, username, permission: opts.permission || 'read' }); },
    async addLineage(fromPath, sourcePath, opts = {}) { lineage.push({ fromPath, sourcePath, relation: opts.relation }); }
  };
}

/**
 * In-memory Dagster with the same interface as createDagsterClient().
 *
 * @returns {Object} fake client, plus runs (Map runId -> run), launches, and
 *   failLaunches (set it to make launchRun throw)
 */
export function fakeDagster() {
  const runs = new Map();
  const launches = [];
  let n = 0;
  return {
    runs, launches, failLaunches: false,
    async launchRun(jobName, opts = {}) {
      if (this.failLaunches) throw new Error('dagster is down');
      const runId = `run-0000000${++n}`;
      launches.push({ jobName, ...opts });
      const tags = { ...opts.tags, ...(opts.partitionKey ? { 'dagster/partition': opts.partitionKey } : {}) };
      runs.set(runId, { runId, jobName, status: 'QUEUED', startTime: null, endTime: null, tags });
      return { runId, status: 'QUEUED' };
    },
    async getRun(runId) {
      const run = runs.get(runId);
      return run ? { ...run, tags: { ...run.tags } } : null;
    },
    runUrl(runId) { return `https://dagster.test/runs/${runId}`; }
  };
}

/**
 * User resolver that trusts X-User-Token as the username (tests only).
 *
 * @returns {{resolve: Function}}
 */
export function fakeUsers() {
  return {
    async resolve({ token, email }) {
      if (!token) { const { UserError } = await import('../../src/lib/user.js'); throw new UserError('no user token'); }
      return { username: token, email: email || `${token}@ucdavis.edu`, source: 'token' };
    }
  };
}

/**
 * A minimal PDF body.
 *
 * @param {string} [text='hello']
 * @returns {Buffer}
 */
export function pdfBytes(text = 'hello') {
  return Buffer.from(`%PDF-1.7\n% ${text}\n%%EOF\n`);
}
