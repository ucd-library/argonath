import { TERMINAL_STATUSES } from './dagster.js';
import {
  requestPaths,
  newRequestId,
  isRequestId,
  requestIdDate,
  isSafeUsername,
  encodePath
} from './paths.js';

const DAY_MS = 24 * 60 * 60 * 1000;
const DOC_LANG_RE = /^[A-Za-z]{2,3}(-[A-Za-z0-9]{2,8})*$/;
const MAX_METADATA_BYTES = 4096;
const MAX_TAG_LENGTH = 200;

// Run tag the workspace_pdf_remediation job writes its result to (argonath dagster/lib/pipeline_remediation.py).
const RESULT_TAG = 'remediation/result';

/**
 * An error with an HTTP status for the controller to send.
 */
export class HttpError extends Error {
  /**
   * @param {number} status - HTTP status
   * @param {string} message
   */
  constructor(status, message) {
    super(message);
    this.name = 'HttpError';
    this.status = status;
  }
}

/**
 * Parses a run's remediation/result tag.
 *
 * @param {Object|null} run - dagster.getRun() result
 * @returns {Object} the result, or {} when there is none (yet)
 */
function runResult(run) {
  try {
    return JSON.parse(run?.tags?.[RESULT_TAG] || '{}');
  } catch (e) {
    return {};
  }
}

/**
 * The overall status of a request from its files' statuses.
 *
 * @param {string[]} statuses - Dagster run statuses, one per file
 * @returns {string} SUCCESS only when every run succeeded; FAILURE or CANCELED
 *   once every run has finished and one didn't; otherwise STARTED or QUEUED
 */
export function overallStatus(statuses) {
  if (statuses.every(s => TERMINAL_STATUSES.has(s))) {
    if (statuses.every(s => s === 'SUCCESS')) return 'SUCCESS';
    return statuses.includes('FAILURE') ? 'FAILURE' : 'CANCELED';
  }
  return statuses.some(s => ['STARTING', 'STARTED', 'SUCCESS', 'FAILURE', 'CANCELED'].includes(s)) ? 'STARTED' : 'QUEUED';
}

/**
 * The remediation workflow: stage PDFs in the caller's workspace, run
 * argonath's workspace_pdf_remediation job once per PDF (input/ -> output/),
 * report on the runs, manage retention and clean up.
 *
 * The service keeps no state of its own. A request lives in its folder
 * (/workspace/[user]/[id]/request.json, with each file's run id) and on its
 * Dagster runs: status, the remediation/result tag (veraPDF outcome) and the
 * remediation/user, client, context, request and item tags. Because the folder
 * is under the caller's own workspace, a request id only resolves for the
 * user who made it.
 *
 * @param {Object} opts
 * @param {Object} opts.config - loadConfig() result
 * @param {Object} opts.cask - createCaskClient() result
 * @param {Object} opts.dagster - createDagsterClient() result
 * @param {Object} opts.logger - logger
 * @param {Function} [opts.now] - () => Date, for tests
 * @param {Function} [opts.random] - () => [0, 1), for tests
 * @returns {Object} service
 */
export function createRemediationService(opts) {
  const { config, cask, dagster, logger } = opts;
  const now = opts.now || (() => new Date());

  /**
   * Loads a request from the caller's workspace.
   *
   * @param {string} id - request id
   * @param {Object} user - createUserResolver().resolve() result
   * @returns {Promise<{paths: Object, request: Object}>}
   * @throws {HttpError} 404 when unknown
   */
  async function loadRequest(id, user) {
    if (!isRequestId(id) || !isSafeUsername(user.username)) throw new HttpError(404, 'remediation request not found');
    const paths = requestPaths({ username: user.username, id });
    const request = await cask.readJson(paths.requestJson);
    if (!request || request.user !== user.username) throw new HttpError(404, 'remediation request not found');
    return { paths, request };
  }

  /**
   * Looks up every run a request launched.
   *
   * @param {Object} request - request.json content
   * @returns {Promise<Map<string, Object>>} runId -> dagster.getRun() result (missing runs left out)
   */
  async function loadRuns(request) {
    const ids = request.files.map(f => f.runId).filter(Boolean);
    const runs = await Promise.all(ids.map(runId => dagster.getRun(runId)));
    return new Map(runs.filter(Boolean).map(run => [run.runId, run]));
  }

  /**
   * A file's run status. A file whose run never launched (or vanished) counts as FAILURE.
   *
   * @param {Object} file - request.json files entry
   * @param {Map<string, Object>} runs - loadRuns() result
   * @returns {string}
   */
  function fileStatus(file, runs) {
    return runs.get(file.runId)?.status || 'FAILURE';
  }

  /**
   * Whether every run of a request has finished.
   *
   * @param {Object} request - request.json content
   * @param {Map<string, Object>} runs - loadRuns() result
   * @returns {boolean}
   */
  function finished(request, runs) {
    return request.files.every(f => TERMINAL_STATUSES.has(fileStatus(f, runs)));
  }

  /**
   * Builds the status a caller sees.
   *
   * @param {Object} paths - requestPaths() result
   * @param {Object} request - request.json content
   * @param {Map<string, Object>} runs - loadRuns() result
   * @returns {Object}
   */
  function describe(paths, request, runs) {
    const items = request.files.map(file => {
      const run = runs.get(file.runId) || null;
      const status = fileStatus(file, runs);
      const result = runResult(run);
      const ok = status === 'SUCCESS';
      const errors = [];
      if (file.launchError) errors.push(`could not start: ${file.launchError}`);
      else if (!run) errors.push('the processing run could not be found');
      else if (TERMINAL_STATUSES.has(status) && !ok) errors.push(`processing ${status.toLowerCase()}; see the run for details`);
      return {
        item: file.item,
        name: file.originalName,
        runId: file.runId,
        status,
        done: TERMINAL_STATUSES.has(status),
        ok: TERMINAL_STATUSES.has(status) ? ok : null,
        errors,
        compliant: result.compliant ?? null,
        passedRules: result.passed_rules ?? null,
        failedRules: result.failed_rules ?? null,
        mode: result.mode ?? null,
        fontsNotEmbedded: result.fonts_not_embedded || [],
        path: ok ? file.outputPath : null,
        download: ok ? `/api/remediations/${request.id}/files/${encodeURIComponent(file.item)}` : null,
        downloadName: file.originalName.replace(/\.pdf$/i, '') + '-accessible.pdf',
        run: file.runId ? dagster.runUrl(file.runId) : null
      };
    });
    const status = overallStatus(items.map(i => i.status));

    return {
      id: request.id,
      status,
      done: TERMINAL_STATUSES.has(status),
      client: request.client,
      context: request.context,
      requestedAt: request.requestedAt,
      expiresAt: request.expiresAt,
      retention: { defaultDays: config.retention.defaultDays, maxDays: config.retention.maxDays },
      items,
      links: {
        folder: `${config.links.cask}/directory${encodePath(paths.folder)}`,
        results: `${config.links.cask}/directory${encodePath(paths.output)}`
      }
    };
  }

  /**
   * Validates client metadata: a small JSON object, stored as is.
   *
   * @param {*} metadata
   * @returns {Object}
   * @throws {HttpError} 400 when it isn't a small object
   */
  function checkMetadata(metadata) {
    if (metadata === undefined || metadata === null) return {};
    if (typeof metadata !== 'object' || Array.isArray(metadata)) throw new HttpError(400, 'metadata must be a JSON object');
    if (Buffer.byteLength(JSON.stringify(metadata)) > MAX_METADATA_BYTES) {
      throw new HttpError(400, `metadata must be under ${MAX_METADATA_BYTES} bytes`);
    }
    return metadata;
  }

  /**
   * Launches one file's workspace_pdf_remediation run.
   *
   * @param {Object} paths - requestPaths() result
   * @param {Object} request - request.json content
   * @param {Object} file - request.json files entry
   * @returns {Promise<{runId: string, status: string}>}
   */
  function launch(paths, request, file) {
    const tags = {
      'remediation/user': request.user,
      'remediation/client': request.client,
      'remediation/request': paths.folder,
      'remediation/item': file.item
    };
    if (request.context) tags['remediation/context'] = request.context;
    return dagster.launchRun(config.dagster.job, {
      config: {
        ops: {
          remediate_pdf: {
            config: {
              input: `cask:${file.inputPath}`,
              output: `cask:${file.outputPath}`,
              doc_lang: request.options.docLang,
              alt_text: request.options.altText
            }
          }
        }
      },
      tags
    });
  }

  return {
    /**
     * Stages PDFs in the caller's workspace and launches one run per PDF.
     *
     * @param {Object} sopts
     * @param {Object} sopts.user - createUserResolver().resolve() result
     * @param {string} sopts.client - calling client's name, e.g. 'samwise' or 'mcp'
     * @param {Array<{originalname: string, buffer: Buffer, size: number}>} sopts.files - PDFs
     * @param {string} [sopts.context] - opaque client context, e.g. an Open WebUI chat id
     * @param {Object} [sopts.metadata] - small client metadata object, stored in request.json
     * @param {string[]} [sopts.sourceIds] - client ids for the files, in the same order
     * @param {string} [sopts.docLang] - document language (BCP-47)
     * @param {boolean} [sopts.altText=true] - generate alt text for images
     * @returns {Promise<Object>} describe() of the new request
     * @throws {HttpError} 400 on bad input, 502 when no run could be launched
     */
    async start(sopts) {
      const { user } = sopts;
      const files = sopts.files || [];
      if (!files.length) throw new HttpError(400, 'no PDF was provided');
      if (files.length > config.server.maxFiles) throw new HttpError(400, `at most ${config.server.maxFiles} PDFs per request`);
      for (const f of files) {
        if (!f.buffer || f.buffer.subarray(0, 5).toString('latin1') !== '%PDF-') {
          throw new HttpError(400, `${f.originalname} is not a PDF`);
        }
      }
      if (!isSafeUsername(user.username)) throw new HttpError(400, `username ${user.username} can't be used as a workspace folder`);
      const docLang = sopts.docLang || config.job.docLang;
      if (!DOC_LANG_RE.test(docLang)) throw new HttpError(400, `invalid document language: ${docLang}`);
      const metadata = checkMetadata(sopts.metadata);
      const context = sopts.context ? String(sopts.context).slice(0, MAX_TAG_LENGTH) : null;

      let paths;
      for (let i = 0; i < 5 && !paths; i++) {
        const candidate = requestPaths({
          username: user.username,
          id: newRequestId({ date: now(), random: opts.random }),
          filenames: files.map(f => f.originalname)
        });
        if (!(await cask.exists(candidate.requestJson))) paths = candidate;
      }
      if (!paths) throw new HttpError(409, 'could not pick a free request id, try again');

      const requestedAt = now();
      const request = {
        version: 3,
        id: paths.id,
        client: sopts.client,
        context,
        metadata,
        user: user.username,
        email: user.email || null,
        requestedAt: requestedAt.toISOString(),
        expiresAt: new Date(requestedAt.getTime() + config.retention.defaultDays * DAY_MS).toISOString(),
        options: { docLang, altText: sopts.altText !== false },
        files: paths.items.map((item, i) => ({
          item: item.item,
          filename: item.filename,
          originalName: item.originalName,
          sourceId: sopts.sourceIds?.[i] || null,
          size: files[i].size ?? files[i].buffer.length,
          inputPath: item.inputPath,
          outputPath: item.outputPath,
          runId: null,
          launchError: null
        }))
      };

      logger.info('staging remediation request', { user: user.username, client: sopts.client, request: paths.folder, files: files.length });
      for (const [i, item] of paths.items.entries()) {
        await cask.write(item.inputPath, files[i].buffer, {
          mimeType: 'application/pdf',
          metadata: {
            remediation: {
              request: paths.id, client: sopts.client, context, originalName: item.originalName,
              sourceId: request.files[i].sourceId, requestedAt: request.requestedAt
            }
          }
        });
      }
      await cask.writeJson(paths.requestJson, request);

      // lets the user browse the folder through the argonath gateway; best
      // effort, since their own workspace may already grant it
      try {
        await cask.grant(paths.folder, user.username);
      } catch (e) {
        logger.warn('could not grant the user read on the request folder', { request: paths.folder, error: e.message });
      }

      const runs = new Map();
      for (const file of request.files) {
        try {
          const run = await launch(paths, request, file);
          file.runId = run.runId;
          runs.set(run.runId, { ...run, tags: {} });
        } catch (e) {
          file.launchError = e.message;
          logger.error('could not launch remediation run', { request: paths.folder, item: file.item, error: e.message });
        }
      }
      await cask.writeJson(paths.requestJson, request, { replace: true });
      if (!runs.size) throw new HttpError(502, `could not start the remediation: ${request.files[0].launchError}`);
      logger.info('launched remediation runs', { request: paths.folder, runs: [...runs.keys()].join(',') });
      return describe(paths, request, runs);
    },

    /**
     * Reports on a request.
     *
     * @param {string} id - request id
     * @param {Object} user - createUserResolver().resolve() result
     * @returns {Promise<Object>} describe() result
     */
    async status(id, user) {
      const { paths, request } = await loadRequest(id, user);
      return describe(paths, request, await loadRuns(request));
    },

    /**
     * The caller's requests, newest first.
     *
     * @param {Object} user - createUserResolver().resolve() result
     * @returns {Promise<Array<{id: string, requestedAt: string, expiresAt: string,
     *   client: string, context: string|null, files: string[]}>>}
     */
    async list(user) {
      if (!isSafeUsername(user.username)) return [];
      const listing = await cask.ls(`/workspace/${user.username}`);
      const ids = (listing?.directories || []).map(d => d.name).filter(isRequestId).sort().reverse();
      const found = [];
      for (const id of ids) {
        const request = await cask.readJson(requestPaths({ username: user.username, id }).requestJson);
        if (!request) continue;
        found.push({
          id,
          requestedAt: request.requestedAt,
          expiresAt: request.expiresAt,
          client: request.client,
          context: request.context,
          files: request.files.map(f => f.originalName)
        });
      }
      return found;
    },

    /**
     * Opens one item's tagged PDF for download.
     *
     * @param {string} id - request id
     * @param {string} item - item key
     * @param {Object} user - createUserResolver().resolve() result
     * @returns {Promise<{response: Response, filename: string}>} cask response, body unread
     * @throws {HttpError} 404 when the item has no tagged PDF yet
     */
    async download(id, item, user) {
      const { request } = await loadRequest(id, user);
      const file = request.files.find(f => f.item === item);
      if (!file || !(await cask.exists(file.outputPath))) throw new HttpError(404, 'no remediated PDF for that item yet');
      const response = await cask.read(file.outputPath);
      return { response, filename: file.originalName.replace(/\.pdf$/i, '') + '-accessible.pdf' };
    },

    /**
     * Changes how long a request is kept. 0 days deletes it now.
     *
     * @param {string} id - request id
     * @param {number} days - days from now
     * @param {Object} user - createUserResolver().resolve() result
     * @returns {Promise<{id: string, deleted: boolean, expiresAt: string|null, days: number}>}
     * @throws {HttpError} 400 on a bad value, 409 when deleting a request still in progress
     */
    async setRetention(id, days, user) {
      const n = Number(days);
      if (!Number.isInteger(n) || n < 0) throw new HttpError(400, 'days must be a whole number of days, 0 or more');
      if (n === 0) return this.remove(id, user);

      const { paths, request } = await loadRequest(id, user);
      const applied = Math.min(n, config.retention.maxDays);
      request.expiresAt = new Date(now().getTime() + applied * DAY_MS).toISOString();
      await cask.writeJson(paths.requestJson, request, { replace: true });
      logger.info('retention changed', { request: paths.folder, days: applied });
      return { id, deleted: false, expiresAt: request.expiresAt, days: applied };
    },

    /**
     * Deletes a request's folder now.
     *
     * @param {string} id - request id
     * @param {Object} user - createUserResolver().resolve() result
     * @returns {Promise<{id: string, deleted: boolean, expiresAt: null, days: number}>}
     * @throws {HttpError} 409 while any of its runs is still going
     */
    async remove(id, user) {
      const { paths, request } = await loadRequest(id, user);
      if (!finished(request, await loadRuns(request))) {
        throw new HttpError(409, 'the remediation is still in progress; delete it once it has finished');
      }
      await cask.removeDir(paths.folder);
      logger.info('request deleted', { request: paths.folder });
      return { id, deleted: true, expiresAt: null, days: 0 };
    },

    /**
     * Finds and deletes expired requests in every user's workspace.
     *
     * A request with no request.json (e.g. staging failed part way) expires
     * DEFAULT_RETENTION_DAYS after the time in its id. A request with a run
     * still going is kept.
     *
     * @param {Object} [copts={}]
     * @param {boolean} [copts.dryRun=false] - only report what would be deleted
     * @returns {Promise<{checked: number, deleted: string[], errors: Object[]}>}
     */
    async cleanup(copts = {}) {
      const at = now();
      const summary = { checked: 0, deleted: [], errors: [] };

      const users = await cask.ls('/workspace');
      for (const userDir of users?.directories || []) {
        if (!isSafeUsername(userDir.name)) continue;
        const listing = await cask.ls(`/workspace/${userDir.name}`);
        for (const dir of listing?.directories || []) {
          if (!isRequestId(dir.name)) continue;
          const paths = requestPaths({ username: userDir.name, id: dir.name });
          summary.checked++;
          try {
            const request = await cask.readJson(paths.requestJson);
            let expiresAt = request?.expiresAt ? new Date(request.expiresAt) : null;
            if (!expiresAt || Number.isNaN(expiresAt.getTime())) {
              expiresAt = new Date(requestIdDate(dir.name).getTime() + config.retention.defaultDays * DAY_MS);
            }
            if (expiresAt > at) continue;
            // runs Dagster can't find (or an unreachable Dagster) count as finished: the request has expired anyway
            if (request?.files && !finished(request, await loadRuns(request).catch(() => new Map()))) continue;
            summary.deleted.push(paths.folder);
            if (!copts.dryRun) await cask.removeDir(paths.folder);
            logger.info(copts.dryRun ? 'would delete expired request' : 'deleted expired request', {
              request: paths.folder, expiresAt: expiresAt.toISOString()
            });
          } catch (e) {
            summary.errors.push({ request: paths.folder, error: e.message });
            logger.error('cleanup failed for request', { request: paths.folder, error: e.message });
          }
        }
      }
      return summary;
    }
  };
}
