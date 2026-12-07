/**
 * Reads a boolean env var.
 *
 * @param {string} value - raw env value
 * @param {boolean} fallback - value when unset
 * @returns {boolean}
 */
function bool(value, fallback) {
  if (value === undefined || value === '') return fallback;
  return ['true', '1', 'yes'].includes(String(value).toLowerCase());
}

/**
 * Reads an integer env var.
 *
 * @param {string} value - raw env value
 * @param {number} fallback - value when unset
 * @returns {number}
 */
function int(value, fallback) {
  const n = parseInt(value, 10);
  return Number.isNaN(n) ? fallback : n;
}

/**
 * Reads a comma separated list env var.
 *
 * @param {string} value - raw env value
 * @param {string} fallback - value when unset
 * @returns {string[]}
 */
function list(value, fallback) {
  return String(value ?? fallback).split(',').map(s => s.trim()).filter(Boolean);
}

/**
 * Parses API_KEYS: comma separated name=key pairs, one per REST client.
 *
 * @param {string} value - e.g. 'samwise=abc123,other=def456'
 * @returns {Array<{name: string, key: string}>}
 * @throws {Error} on a malformed pair or a duplicate name
 */
export function parseApiKeys(value) {
  const clients = [];
  for (const pair of list(value, '')) {
    const i = pair.indexOf('=');
    const name = pair.slice(0, i).trim();
    const key = pair.slice(i + 1).trim();
    if (i < 1 || !key || !/^[a-z0-9-]+$/.test(name)) {
      throw new Error('API_KEYS entries must be name=key with a lowercase name');
    }
    if (clients.some(c => c.name === name)) throw new Error(`API_KEYS has client ${name} twice`);
    clients.push({ name, key });
  }
  return clients;
}

/**
 * Parses KEYCLOAK_TRUSTED: comma separated issuer=client1|client2 entries, one
 * per Keycloak realm whose user tokens are accepted. An entry with no clients
 * (e.g. 'https://kc/realms/x=') accepts tokens issued to any client in that realm.
 *
 * @param {string} value - e.g. 'https://kc/realms/internal=samwise|ollama,https://kc/realms/other=foo'
 * @returns {Array<{issuer: string, clientIds: string[]}>}
 * @throws {Error} on a malformed entry or a duplicate issuer
 */
export function parseTrusted(value) {
  const trusted = [];
  for (const entry of list(value, '')) {
    const i = entry.lastIndexOf('=');
    const issuer = entry.slice(0, i).trim().replace(/\/+$/, '');
    if (i < 1 || !/^https?:\/\/[^/]+/.test(issuer)) {
      throw new Error('KEYCLOAK_TRUSTED entries must be issuer=client1|client2 with an http(s) issuer url');
    }
    if (trusted.some(t => t.issuer === issuer)) throw new Error(`KEYCLOAK_TRUSTED has issuer ${issuer} twice`);
    const clientIds = entry.slice(i + 1).split('|').map(s => s.trim()).filter(Boolean);
    trusted.push({ issuer, clientIds });
  }
  return trusted;
}

/**
 * Resolves the trusted Keycloak issuers. KEYCLOAK_TRUSTED wins when set; otherwise
 * KEYCLOAK_ISSUER and KEYCLOAK_CLIENT_IDS describe a single realm.
 *
 * @param {Object} env - env source
 * @returns {Array<{issuer: string, clientIds: string[]}>}
 */
function trustedIssuers(env) {
  if (env.KEYCLOAK_TRUSTED) return parseTrusted(env.KEYCLOAK_TRUSTED);
  return [{
    issuer: (env.KEYCLOAK_ISSUER || 'https://auth.library.ucdavis.edu/realms/internal').replace(/\/+$/, ''),
    clientIds: list(env.KEYCLOAK_CLIENT_IDS, 'samwise')
  }];
}

/**
 * Builds the service config from env vars. Everything is env driven so the
 * k8s deployment only needs a configmap and one secret.
 *
 * Env vars:
 *   PORT                       → server.port (3000)
 *   API_KEYS                   → server.clients, name=key pairs for REST clients, e.g. 'samwise=<key>'
 *   MAX_UPLOAD_MB              → server.maxUploadMb (50)
 *   MAX_FILES                  → server.maxFiles (10), PDFs per request
 *   DAGSTER_URL                → dagster.url ('http://dagster-ui:3000/dagster')
 *   DAGSTER_LOCATION           → dagster.location ('defs.py')
 *   DAGSTER_REPOSITORY         → dagster.repository ('__repository__')
 *   DAGSTER_JOB                → dagster.job ('workspace_pdf_remediation'), run once per PDF
 *   CASK_API_URL               → cask.apiUrl ('http://cask:3001/cask/api')
 *   CASK_SERVICE_USER          → cask.serviceUser ('bridge'), sent as the trusted
 *                                x-anduin-user; needs the cask admin role
 *   KEYCLOAK_TRUSTED           → auth.trusted, realms whose user tokens (REST X-User-Token and
 *                                MCP bearer tokens) are accepted, as issuer=client1|client2
 *                                entries, comma separated; see parseTrusted()
 *   KEYCLOAK_ISSUER            → single realm shorthand used when KEYCLOAK_TRUSTED is unset
 *                                ('https://auth.library.ucdavis.edu/realms/internal')
 *   KEYCLOAK_CLIENT_IDS        → azp values accepted from KEYCLOAK_ISSUER, comma separated
 *                                ('samwise'); set to '' explicitly to accept any client
 *   USERNAME_CLAIM             → auth.usernameClaim ('preferred_username')
 *   ALLOW_EMAIL_FALLBACK       → auth.allowEmailFallback (false); REST only, use the email
 *                                local part when the client can't forward a Keycloak token
 *   MCP_ENABLED                → mcp.enabled (true)
 *   MCP_FETCH_HOSTS            → mcp.fetchHosts, comma separated hosts remediate_pdf may
 *                                download a PDF from over https ('' = no URL sources)
 *   DEFAULT_RETENTION_DAYS     → retention.defaultDays (7)
 *   MAX_RETENTION_DAYS         → retention.maxDays (30)
 *   PUBLIC_CASK_URL            → links.cask ('https://argonath.library.ucdavis.edu/cask')
 *   PUBLIC_DAGSTER_URL         → links.dagster ('https://argonath.library.ucdavis.edu/dagster')
 *   DEFAULT_DOC_LANG           → job.docLang ('en-US')
 *
 * @param {Object} [opts={}]
 * @param {Object} [opts.env=process.env] - env source, for tests
 * @param {boolean} [opts.requireClients=true] - throw when there are no API_KEYS and MCP is off
 * @returns {Object} resolved config
 */
export function loadConfig(opts = {}) {
  const env = opts.env || process.env;
  const requireClients = opts.requireClients ?? true;

  const config = {
    server: {
      port: int(env.PORT, 3000),
      clients: parseApiKeys(env.API_KEYS),
      maxUploadMb: int(env.MAX_UPLOAD_MB, 50),
      maxFiles: int(env.MAX_FILES, 10)
    },
    dagster: {
      url: (env.DAGSTER_URL || 'http://dagster-ui:3000/dagster').replace(/\/+$/, ''),
      location: env.DAGSTER_LOCATION || 'defs.py',
      repository: env.DAGSTER_REPOSITORY || '__repository__',
      job: env.DAGSTER_JOB || 'workspace_pdf_remediation'
    },
    cask: {
      apiUrl: (env.CASK_API_URL || 'http://cask:3001/cask/api').replace(/\/+$/, ''),
      serviceUser: env.CASK_SERVICE_USER || 'bridge'
    },
    auth: {
      trusted: trustedIssuers(env),
      usernameClaim: env.USERNAME_CLAIM || 'preferred_username',
      allowEmailFallback: bool(env.ALLOW_EMAIL_FALLBACK, false)
    },
    mcp: {
      enabled: bool(env.MCP_ENABLED, true),
      fetchHosts: list(env.MCP_FETCH_HOSTS, '').map(h => h.toLowerCase())
    },
    retention: {
      defaultDays: int(env.DEFAULT_RETENTION_DAYS, 7),
      maxDays: int(env.MAX_RETENTION_DAYS, 30)
    },
    links: {
      cask: (env.PUBLIC_CASK_URL || 'https://argonath.library.ucdavis.edu/cask').replace(/\/+$/, ''),
      dagster: (env.PUBLIC_DAGSTER_URL || 'https://argonath.library.ucdavis.edu/dagster').replace(/\/+$/, '')
    },
    job: {
      docLang: env.DEFAULT_DOC_LANG || 'en-US'
    }
  };

  if (requireClients && !config.server.clients.length && !config.mcp.enabled) {
    throw new Error('set API_KEYS (name=key pairs) or enable MCP');
  }
  return config;
}
