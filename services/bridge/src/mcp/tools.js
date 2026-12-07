import { z } from 'zod';
import { McpServer } from '@modelcontextprotocol/sdk/server/mcp.js';
import { HttpError } from '../lib/remediation.js';

// Client name MCP requests are recorded under (request.json client, remediation/client tag).
export const MCP_CLIENT = 'mcp';

/**
 * A tool result carrying a JSON value as text.
 *
 * @param {*} value
 * @returns {Object}
 */
function jsonResult(value) {
  return { content: [{ type: 'text', text: JSON.stringify(value, null, 2) }] };
}

/**
 * A tool error result.
 *
 * @param {string} message
 * @returns {Object}
 */
function errorResult(message) {
  return { isError: true, content: [{ type: 'text', text: message }] };
}

/**
 * Runs a tool body, turning HttpErrors (and anything else) into tool errors
 * the model can read, instead of protocol errors.
 *
 * @param {Function} fn - async () => tool result
 * @param {Object} logger
 * @returns {Promise<Object>}
 */
async function guarded(fn, logger) {
  try {
    return await fn();
  } catch (e) {
    if (!(e instanceof HttpError)) logger.error('mcp tool failed', { error: e.message });
    return errorResult(e.message);
  }
}

/**
 * Reads a response body into a Buffer, refusing anything over a size cap.
 *
 * @param {Response} res - fetch response
 * @param {number} maxBytes
 * @returns {Promise<Buffer>}
 * @throws {HttpError} 400 when it is too big
 */
async function readCapped(res, maxBytes) {
  const length = Number(res.headers.get('content-length'));
  if (length && length > maxBytes) throw new HttpError(400, `file is over the ${maxBytes / 1024 / 1024} MB limit`);
  const chunks = [];
  let total = 0;
  for await (const chunk of res.body) {
    total += chunk.length;
    if (total > maxBytes) throw new HttpError(400, `file is over the ${maxBytes / 1024 / 1024} MB limit`);
    chunks.push(chunk);
  }
  return Buffer.concat(chunks);
}

/**
 * Builds the MCP server for one request, bound to the authenticated user.
 *
 * Tools:
 *   remediate_pdf             start remediating 1+ PDFs (cask path, allowed https URL or base64)
 *   get_remediation           status and per-file results
 *   list_remediations         the user's requests
 *   download_remediated_pdf   a tagged PDF, as an embedded resource
 *   set_remediation_retention keep the files n days (0 = delete now)
 *
 * @param {Object} opts
 * @param {Object} opts.config - loadConfig() result
 * @param {Object} opts.user - createUserResolver().resolve() result
 * @param {Object} opts.cask - createCaskClient() result
 * @param {Object} opts.remediations - createRemediationService() result
 * @param {Object} opts.logger
 * @param {Function} [opts.fetch=globalThis.fetch] - for URL sources, for tests
 * @returns {McpServer}
 */
export function createMcpServer(opts) {
  const { config, user, cask, remediations, logger } = opts;
  const fetchFn = opts.fetch || globalThis.fetch;
  const maxBytes = config.server.maxUploadMb * 1024 * 1024;

  const server = new McpServer({ name: 'bridge', version: '0.1.0' });

  /**
   * Loads one remediate_pdf source into an upload-like file.
   *
   * @param {Object} source - {cask_path|url|pdf_base64, filename}
   * @returns {Promise<{originalname: string, buffer: Buffer, size: number}>}
   * @throws {HttpError} 400 on a bad source, 403/404 when the user can't read it
   */
  async function loadSource(source) {
    const given = ['cask_path', 'url', 'pdf_base64'].filter(k => source[k]);
    if (given.length !== 1) throw new HttpError(400, 'each source needs exactly one of cask_path, url or pdf_base64');

    if (source.cask_path) {
      const path = '/' + source.cask_path.replace(/^cask:/, '').replace(/^\/+/, '');
      if (path.split('/').includes('..')) throw new HttpError(400, 'cask_path may not contain ..');
      let res;
      try {
        res = await cask.readAs(path, user.username);
      } catch (e) {
        if (e.status === 403 || e.status === 404) throw new HttpError(e.status, `you can't read ${path} in cask`);
        throw e;
      }
      const buffer = await readCapped(res, maxBytes);
      return { originalname: source.filename || path.split('/').pop(), buffer, size: buffer.length };
    }

    if (source.url) {
      let url;
      try {
        url = new URL(source.url);
      } catch (e) {
        throw new HttpError(400, `not a URL: ${source.url}`);
      }
      if (url.protocol !== 'https:' || !config.mcp.fetchHosts.includes(url.hostname.toLowerCase())) {
        throw new HttpError(400, `URL sources must be https on an allowed host (${config.mcp.fetchHosts.join(', ') || 'none configured'}); use cask_path or pdf_base64 instead`);
      }
      const res = await fetchFn(url, { redirect: 'error' });
      if (!res.ok) throw new HttpError(400, `fetching ${url} failed: ${res.status}`);
      const buffer = await readCapped(res, maxBytes);
      const name = source.filename || decodeURIComponent(url.pathname.split('/').pop() || 'document.pdf');
      return { originalname: name, buffer, size: buffer.length };
    }

    const buffer = Buffer.from(source.pdf_base64, 'base64');
    if (buffer.length > maxBytes) throw new HttpError(400, `file is over the ${config.server.maxUploadMb} MB limit`);
    return { originalname: source.filename || 'document.pdf', buffer, size: buffer.length };
  }

  server.registerTool('remediate_pdf', {
    title: 'Remediate PDFs for accessibility',
    description: 'Start making PDFs accessible with argonath: OCR text layer, PDF/UA-1 tagging, '
      + 'alt text for images, veraPDF validation. Returns a request id right away; each PDF is '
      + 'processed in the background (usually a few minutes). '
      + 'Poll get_remediation with the id, then fetch each file with download_remediated_pdf. '
      + 'Each source is a cask path the user can read, an https URL on an allowed host, or the PDF as base64.',
    inputSchema: {
      sources: z.array(z.object({
        cask_path: z.string().optional().describe('CaskFS path, e.g. /workspace/jdoe/box-1/source/report.pdf'),
        url: z.string().optional().describe('https URL on an allowed host'),
        pdf_base64: z.string().optional().describe('the PDF itself, base64 encoded'),
        filename: z.string().optional().describe('name to record for the file')
      })).min(1).max(config.server.maxFiles).describe('the PDFs to remediate'),
      doc_lang: z.string().optional().describe(`document language, BCP-47 (default ${config.job.docLang})`),
      alt_text: z.boolean().optional().describe('generate alt text for images (default true)'),
      context: z.string().optional().describe('free text to group requests by, e.g. a project or ticket')
    }
  }, async args => guarded(async () => {
    const files = [];
    for (const source of args.sources) files.push(await loadSource(source));
    const status = await remediations.start({
      user, client: MCP_CLIENT, files, context: args.context, docLang: args.doc_lang, altText: args.alt_text
    });
    return jsonResult(status);
  }, logger));

  server.registerTool('get_remediation', {
    title: 'Get a remediation',
    description: 'Status of a remediation request and each file\'s result, including the veraPDF '
      + 'PDF/UA-1 check (compliant, passedRules, failedRules). status is QUEUED, STARTED, SUCCESS, '
      + 'FAILURE or CANCELED; done is true once nothing more will change.',
    inputSchema: { id: z.string().describe('request id from remediate_pdf') },
    annotations: { readOnlyHint: true }
  }, async args => guarded(async () => jsonResult(await remediations.status(args.id, user)), logger));

  server.registerTool('list_remediations', {
    title: 'List remediations',
    description: 'Your remediation requests, newest first.',
    annotations: { readOnlyHint: true }
  }, async () => guarded(async () => jsonResult(await remediations.list(user)), logger));

  server.registerTool('download_remediated_pdf', {
    title: 'Download a remediated PDF',
    description: 'One remediated (tagged) PDF, as an embedded PDF resource.',
    inputSchema: {
      id: z.string().describe('request id'),
      item: z.string().describe('the item key from get_remediation')
    },
    annotations: { readOnlyHint: true }
  }, async args => guarded(async () => {
    const { response, filename } = await remediations.download(args.id, args.item, user);
    const buffer = await readCapped(response, maxBytes * 2);
    return {
      content: [
        { type: 'text', text: `${filename} (${buffer.length} bytes)` },
        {
          type: 'resource',
          resource: {
            uri: `bridge://${args.id}/${encodeURIComponent(args.item)}/${encodeURIComponent(filename)}`,
            mimeType: 'application/pdf',
            blob: buffer.toString('base64')
          }
        }
      ]
    };
  }, logger));

  server.registerTool('set_remediation_retention', {
    title: 'Keep or delete a remediation',
    description: `Keep a request's files for this many days from now (at most ${config.retention.maxDays}), or 0 to delete them now.`,
    inputSchema: {
      id: z.string().describe('request id'),
      days: z.number().int().min(0).describe('days to keep, 0 deletes now')
    },
    annotations: { destructiveHint: true }
  }, async args => guarded(async () => jsonResult(await remediations.setRetention(args.id, args.days, user)), logger));

  return server;
}
