/**
 * CaskFS path conventions for remediation requests (argonath
 * docs/cask-conventions.md, "Workspace Layout"). Each request is a folder in
 * the requesting user's workspace:
 *
 *   /workspace/[username]/[id]/request.json
 *   /workspace/[username]/[id]/input/[file].pdf    the uploaded PDFs
 *   /workspace/[username]/[id]/output/[file].pdf   the tagged PDFs
 *
 * [id] is 'remediation-[ts]-[rand]', which is also the request id clients see.
 * There is no source/ directory, so the folder never becomes a Dagster
 * workspace partition: each PDF is its own workspace_pdf_remediation run.
 *
 * @module paths
 */

const REQUEST_TS_RE = /^\d{8}T\d{6}$/;
const ID_RE = /^remediation-(\d{8}T\d{6})-([a-z0-9]{4})$/;
const USERNAME_RE = /^[A-Za-z0-9][A-Za-z0-9._@-]{0,127}$/;

/**
 * Lowercase, dash separated, filesystem and URL safe slug.
 *
 * @param {string} value - any string
 * @param {Object} [opts={}]
 * @param {number} [opts.maxLength=60] - truncate to this many characters
 * @param {string} [opts.fallback='file'] - used when nothing survives slugging
 * @returns {string}
 */
export function slugify(value, opts = {}) {
  const maxLength = opts.maxLength ?? 60;
  const slug = String(value || '')
    .normalize('NFKD')
    .replace(/[̀-ͯ]/g, '')
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '')
    .slice(0, maxLength)
    .replace(/-+$/g, '');
  return slug || (opts.fallback ?? 'file');
}

/**
 * A safe filename for a PDF: slugged stem plus '.pdf'.
 *
 * @param {string} name - original filename
 * @returns {string} e.g. 'annual-report-2024.pdf'
 */
export function pdfFilename(name) {
  const stem = String(name || '').replace(/\.pdf$/i, '');
  return `${slugify(stem, { maxLength: 80, fallback: 'document' })}.pdf`;
}

/**
 * The request timestamp, in UTC.
 *
 * @param {Date} [date=new Date()]
 * @returns {string} e.g. '20261117T201530'
 */
export function requestTimestamp(date = new Date()) {
  return date.toISOString().replace(/[-:]/g, '').replace(/\.\d+Z$/, '');
}

/**
 * Parses a requestTimestamp() value back to a Date.
 *
 * @param {string} value - e.g. '20261117T201530'
 * @returns {Date|null} null when it isn't a request timestamp
 */
export function parseRequestTimestamp(value) {
  if (!REQUEST_TS_RE.test(String(value || ''))) return null;
  const m = value.match(/^(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})$/);
  return new Date(Date.UTC(+m[1], +m[2] - 1, +m[3], +m[4], +m[5], +m[6]));
}

/**
 * A new request id.
 *
 * @param {Object} [opts={}]
 * @param {Date} [opts.date=new Date()] - request time
 * @param {Function} [opts.random=Math.random] - () => [0, 1), for tests
 * @returns {string} e.g. 'remediation-20261117T201530-k3x9'
 */
export function newRequestId(opts = {}) {
  const random = opts.random || Math.random;
  let suffix = '';
  for (let i = 0; i < 4; i++) suffix += '0123456789abcdefghijklmnopqrstuvwxyz'[Math.floor(random() * 36)];
  return `remediation-${requestTimestamp(opts.date || new Date())}-${suffix}`;
}

/**
 * Whether a string is a newRequestId() value.
 *
 * @param {string} id
 * @returns {boolean}
 */
export function isRequestId(id) {
  return ID_RE.test(String(id || ''));
}

/**
 * When a request id was made.
 *
 * @param {string} id - newRequestId() value
 * @returns {Date|null}
 */
export function requestIdDate(id) {
  const m = String(id || '').match(ID_RE);
  return m ? parseRequestTimestamp(m[1]) : null;
}

/**
 * Whether a username is safe to use as a workspace path segment.
 *
 * @param {string} username
 * @returns {boolean}
 */
export function isSafeUsername(username) {
  return USERNAME_RE.test(String(username || '')) && !String(username).includes('..');
}

/**
 * All the CaskFS paths for one remediation request.
 *
 * Each uploaded file keeps its own slugged filename in input/ and output/; a
 * duplicate slug gets a numeric suffix. An item's key (used in download
 * routes) is its filename without '.pdf'.
 *
 * @param {Object} opts
 * @param {string} opts.username - the requesting user (their workspace)
 * @param {string} opts.id - newRequestId()
 * @param {string[]} [opts.filenames=[]] - original filenames, in upload order
 * @returns {{username: string, id: string, folder: string, input: string,
 *   output: string, requestJson: string, items: Array<{item: string,
 *   filename: string, originalName: string, inputPath: string, outputPath: string}>}}
 * @throws {Error} on an unsafe username or a malformed id
 */
export function requestPaths(opts) {
  const { username, id } = opts;
  if (!isSafeUsername(username)) throw new Error(`unsafe username for a workspace path: ${username}`);
  if (!isRequestId(id)) throw new Error(`not a remediation request id: ${id}`);
  const folder = `/workspace/${username}/${id}`;

  const used = new Set();
  const items = (opts.filenames || []).map(originalName => {
    const base = pdfFilename(originalName).replace(/\.pdf$/, '');
    let item = base;
    for (let n = 2; used.has(item); n++) item = `${base}-${n}`;
    used.add(item);
    const filename = `${item}.pdf`;
    return {
      item,
      filename,
      originalName,
      inputPath: `${folder}/input/${filename}`,
      outputPath: `${folder}/output/${filename}`
    };
  });

  return {
    username,
    id,
    folder,
    input: `${folder}/input`,
    output: `${folder}/output`,
    requestJson: `${folder}/request.json`,
    items
  };
}

/**
 * Encodes each segment of an absolute path for use in a URL.
 *
 * @param {string} path - absolute path
 * @returns {string}
 */
export function encodePath(path) {
  return String(path).split('/').map(encodeURIComponent).join('/');
}
