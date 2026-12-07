import express, { Router } from 'express';
import { Readable } from 'stream';
import multer from 'multer';
import { HttpError } from '../lib/remediation.js';
import { logger } from '../lib/logger.js';

/**
 * Sends an error as JSON, mapping HttpError to its status.
 *
 * @param {import('express').Response} res
 * @param {Error} e
 * @param {Object} [fields] - extra log fields
 */
function sendError(res, e, fields = {}) {
  if (e instanceof HttpError) {
    return res.status(e.status).json({ error: e.message });
  }
  logger.error('request failed', { ...fields, error: e.message });
  return res.status(502).json({ error: `remediation service error: ${e.message}` });
}

/**
 * Parses a list form field: a JSON array or a comma separated string.
 *
 * @param {string|string[]} value
 * @returns {string[]}
 */
function listField(value) {
  if (Array.isArray(value)) return value;
  if (!value) return [];
  try {
    const parsed = JSON.parse(value);
    if (Array.isArray(parsed)) return parsed.map(String);
  } catch (e) {
    // not JSON
  }
  return String(value).split(',').map(s => s.trim());
}

/**
 * Parses a JSON object form field.
 *
 * @param {string} value
 * @returns {Object|undefined} undefined when unset
 * @throws {HttpError} 400 when it isn't JSON
 */
function jsonObjectField(value) {
  if (value === undefined || value === '') return undefined;
  try {
    return JSON.parse(value);
  } catch (e) {
    throw new HttpError(400, 'metadata must be JSON');
  }
}

/**
 * Remediation routes, mounted at /api/remediations.
 *
 *   POST   /                 multipart: file (1+ PDFs), context, metadata (JSON object),
 *                            sourceIds (JSON array), docLang, altText
 *   GET    /                 the caller's requests
 *   GET    /:id              status, per-file results and links
 *   GET    /:id/files/:item  the item's remediated (tagged) PDF
 *   PATCH  /:id              {days}: keep the files this many days from now (0 = delete now)
 *   DELETE /:id              delete the files now
 *
 * @param {Object} opts
 * @param {Object} opts.config - loadConfig() result
 * @param {Function} opts.auth - createAuth() middleware
 * @param {Object} opts.remediations - createRemediationService() result
 * @returns {import('express').Router}
 */
export default function remediationsController(opts) {
  const { config, auth, remediations } = opts;
  const router = Router();
  const upload = multer({
    storage: multer.memoryStorage(),
    // decode non-ASCII filenames as UTF-8 rather than latin1
    defParamCharset: 'utf8',
    limits: { fileSize: config.server.maxUploadMb * 1024 * 1024, files: config.server.maxFiles }
  });

  router.use(auth);

  router.post('/', (req, res, next) => {
    upload.array('file', config.server.maxFiles)(req, res, err => {
      if (err) return res.status(400).json({ error: err.message });
      next();
    });
  }, async (req, res) => {
    try {
      const result = await remediations.start({
        user: req.caller,
        client: req.client,
        files: req.files || [],
        context: req.body.context,
        metadata: jsonObjectField(req.body.metadata),
        sourceIds: listField(req.body.sourceIds),
        docLang: req.body.docLang,
        altText: req.body.altText === undefined ? true : !['false', '0', 'no'].includes(String(req.body.altText).toLowerCase())
      });
      res.status(201).json(result);
    } catch (e) {
      sendError(res, e, { route: 'start', user: req.caller?.username });
    }
  });

  router.get('/', async (req, res) => {
    try {
      res.json({ requests: await remediations.list(req.caller) });
    } catch (e) {
      sendError(res, e, { route: 'list', user: req.caller?.username });
    }
  });

  router.get('/:id', async (req, res) => {
    try {
      res.json(await remediations.status(req.params.id, req.caller));
    } catch (e) {
      sendError(res, e, { route: 'status', id: req.params.id });
    }
  });

  router.get('/:id/files/:item', async (req, res) => {
    try {
      const { response, filename } = await remediations.download(req.params.id, req.params.item, req.caller);
      res.setHeader('Content-Type', 'application/pdf');
      res.setHeader('Content-Disposition', `attachment; filename="${filename.replace(/["\\\r\n]/g, '_')}"`);
      const length = response.headers.get('content-length');
      if (length) res.setHeader('Content-Length', length);
      Readable.fromWeb(response.body).pipe(res);
    } catch (e) {
      sendError(res, e, { route: 'download', id: req.params.id });
    }
  });

  router.patch('/:id', express.json({ limit: '10kb' }), async (req, res) => {
    try {
      res.json(await remediations.setRetention(req.params.id, req.body?.days, req.caller));
    } catch (e) {
      sendError(res, e, { route: 'retention', id: req.params.id });
    }
  });

  router.delete('/:id', async (req, res) => {
    try {
      res.json(await remediations.remove(req.params.id, req.caller));
    } catch (e) {
      sendError(res, e, { route: 'delete', id: req.params.id });
    }
  });

  return router;
}

