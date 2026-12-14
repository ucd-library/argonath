import { encodePath } from './paths.js';

/**
 * An error from the CaskFS API, carrying its HTTP status.
 */
export class CaskError extends Error {
  /**
   * @param {string} message
   * @param {Object} [opts={}]
   * @param {number} [opts.status] - HTTP status
   * @param {string} [opts.path] - CaskFS path the request was about
   */
  constructor(message, opts = {}) {
    super(message);
    this.name = 'CaskError';
    this.status = opts.status;
    this.path = opts.path;
  }
}

/**
 * Minimal CaskFS REST client. Talks to cask directly inside the cluster and
 * identifies as a trusted service user via the x-anduin-user header (the same
 * way argonath's dagster workers do), so that user needs the cask admin role
 * (cmds/prod-init.sh SERVICE_ADMIN_USERS).
 *
 * @param {Object} config - loadConfig() result
 * @param {Object} [opts={}]
 * @param {Function} [opts.fetch=globalThis.fetch] - fetch implementation, for tests
 * @returns {Object} client
 */
export function createCaskClient(config, opts = {}) {
  const fetchFn = opts.fetch || globalThis.fetch;
  const baseUrl = config.cask.apiUrl;
  const userHeader = JSON.stringify({ username: config.cask.serviceUser });

  /**
   * Sends one request to the CaskFS API.
   *
   * @param {string} method - HTTP method
   * @param {string} route - API route, e.g. '/fs/bronze/x'
   * @param {Object} [ropts={}]
   * @param {Object} [ropts.query] - query string params
   * @param {Object} [ropts.headers] - extra headers
   * @param {*} [ropts.body] - request body
   * @param {Object} [ropts.json] - JSON body (sets content-type)
   * @param {number[]} [ropts.okStatuses] - non-2xx statuses to treat as success
   * @param {string} [ropts.path] - CaskFS path, for error messages
   * @param {string} [ropts.asUser] - act as this user instead of the service user, so cask
   *   applies that user's ACLs
   * @returns {Promise<Response>}
   * @throws {CaskError} on any other non-2xx status
   */
  async function request(method, route, ropts = {}) {
    const url = new URL(baseUrl + route);
    for (const [k, v] of Object.entries(ropts.query || {})) {
      if (v !== undefined && v !== null) url.searchParams.set(k, String(v));
    }
    const user = ropts.asUser ? JSON.stringify({ username: ropts.asUser }) : userHeader;
    const headers = { 'x-anduin-user': user, ...(ropts.headers || {}) };
    let body = ropts.body;
    if (ropts.json !== undefined) {
      headers['Content-Type'] = 'application/json';
      body = JSON.stringify(ropts.json);
    }
    const res = await fetchFn(url, { method, headers, body, duplex: body && typeof body.pipe === 'function' ? 'half' : undefined });
    if (!res.ok && !(ropts.okStatuses || []).includes(res.status)) {
      const text = await res.text().catch(() => '');
      throw new CaskError(`cask ${method} ${route} failed: ${res.status} ${text.slice(0, 300)}`, {
        status: res.status, path: ropts.path
      });
    }
    return res;
  }

  return {
    /**
     * Creates a directory and its missing parents. An existing directory is fine.
     *
     * @param {string} path - absolute CaskFS directory
     * @returns {Promise<void>}
     */
    async mkdir(path) {
      await request('POST', `/dir${encodePath(path)}`, { okStatuses: [409], path });
    },

    /**
     * Writes a file.
     *
     * @param {string} path - absolute CaskFS file path
     * @param {Buffer|string|ReadableStream} body - file content
     * @param {Object} [wopts={}]
     * @param {string} [wopts.mimeType] - content type
     * @param {Object} [wopts.metadata] - cask file metadata (only settable at write time)
     * @param {boolean} [wopts.replace=false] - overwrite an existing file (PUT)
     * @returns {Promise<Object>} cask's write result
     */
    async write(path, body, wopts = {}) {
      const query = {};
      if (wopts.metadata) query.metadata = JSON.stringify(wopts.metadata);
      const headers = { 'Content-Type': wopts.mimeType || 'application/octet-stream' };
      const res = await request(wopts.replace ? 'PUT' : 'POST', `/fs${encodePath(path)}`, {
        query, headers, body, path
      });
      return res.json().catch(() => ({}));
    },

    /**
     * Writes a JSON file.
     *
     * @param {string} path - absolute CaskFS file path
     * @param {Object} data - JSON-serializable value
     * @param {Object} [wopts={}] - write() opts (mimeType is set for you)
     * @returns {Promise<Object>}
     */
    async writeJson(path, data, wopts = {}) {
      return this.write(path, JSON.stringify(data, null, 2), { ...wopts, mimeType: 'application/json' });
    },

    /**
     * Reads a file.
     *
     * @param {string} path - absolute CaskFS file path
     * @returns {Promise<Response>} the fetch response, body unread (stream it or call .json())
     */
    async read(path) {
      return request('GET', `/fs${encodePath(path)}`, { path });
    },

    /**
     * Reads a file as another user, so cask checks that user can read it.
     *
     * @param {string} path - absolute CaskFS file path
     * @param {string} username - the user to read as
     * @returns {Promise<Response>} the fetch response, body unread
     * @throws {CaskError} with status 403/404 when the user can't read it
     */
    async readAs(path, username) {
      return request('GET', `/fs${encodePath(path)}`, { path, asUser: username });
    },

    /**
     * Reads and parses a JSON file.
     *
     * @param {string} path - absolute CaskFS file path
     * @returns {Promise<Object|null>} null when the file doesn't exist
     */
    async readJson(path) {
      const res = await request('GET', `/fs${encodePath(path)}`, { okStatuses: [404], path });
      if (res.status === 404) return null;
      return res.json();
    },

    /**
     * Whether a file exists.
     *
     * @param {string} path - absolute CaskFS file path
     * @returns {Promise<boolean>}
     */
    async exists(path) {
      const res = await request('GET', `/fs${encodePath(path)}`, {
        query: { metadata: 'true' }, okStatuses: [404], path
      });
      return res.status !== 404;
    },

    /**
     * Lists a directory, every page.
     *
     * @param {string} path - absolute CaskFS directory
     * @returns {Promise<{files: Object[], directories: Object[]}|null>} cask's rows
     *   (files have filename/filepath, directories have name/fullname), or null
     *   when the directory doesn't exist
     */
    async ls(path) {
      const pageSize = 500;
      const files = [];
      const directories = [];
      let offset = 0;
      for (;;) {
        const res = await request('GET', `/dir${encodePath(path)}`, {
          query: { limit: pageSize, offset }, okStatuses: [404], path
        });
        if (res.status === 404) return offset === 0 ? null : { files, directories };
        const body = await res.json();
        files.push(...(body.files || []));
        directories.push(...(body.directories || []));
        const got = (body.files || []).length + (body.directories || []).length;
        offset += pageSize;
        if (got === 0 || offset >= (body.totalCount || 0)) break;
      }
      return { files, directories };
    },

    /**
     * Deletes a directory and everything under it. A missing directory is fine.
     *
     * @param {string} path - absolute CaskFS directory
     * @returns {Promise<void>}
     */
    async removeDir(path) {
      await request('DELETE', `/fs${encodePath(path)}`, {
        query: { directory: 'true', ignoreMissing: 'true' }, okStatuses: [404], path
      });
    },

    /**
     * Grants a user a permission on a directory (inherited by its children).
     *
     * @param {string} path - absolute CaskFS directory
     * @param {string} username - cask/Keycloak username
     * @param {Object} [gopts={}]
     * @param {string} [gopts.permission='read'] - read, write or admin
     * @returns {Promise<void>}
     */
    async grant(path, username, gopts = {}) {
      await request('POST', `/acl/directory${encodePath(path)}/permissions`, {
        json: { principal: username, principalType: 'user', permission: gopts.permission || 'read' },
        path
      });
    },

    /**
     * Records that one file was derived from another.
     *
     * @param {string} fromPath - the derived file
     * @param {string} sourcePath - the file it was derived from
     * @param {Object} [lopts={}]
     * @param {string} [lopts.relation] - lineage relation
     * @returns {Promise<void>}
     */
    async addLineage(fromPath, sourcePath, lopts = {}) {
      await request('POST', '/lineage/add', {
        json: { fromPath, sourcePath, relation: lopts.relation }, path: fromPath
      });
    }
  };
}
