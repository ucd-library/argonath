import express from 'express';
import { createCaskClient } from './lib/cask.js';
import { createDagsterClient } from './lib/dagster.js';
import { createUserResolver } from './lib/user.js';
import { createRemediationService } from './lib/remediation.js';
import { logger } from './lib/logger.js';
import createAuth from './middleware/auth.js';
import remediationsController from './controllers/remediations.js';
import mcpRoute from './mcp/route.js';

/**
 * Builds the remediation service and its clients from config. Any of them can
 * be passed in instead (tests).
 *
 * @param {Object} config - loadConfig() result
 * @param {Object} [opts={}]
 * @param {Object} [opts.cask] - createCaskClient() result
 * @param {Object} [opts.dagster] - createDagsterClient() result
 * @param {Object} [opts.users] - createUserResolver() result
 * @param {Function} [opts.now] - () => Date
 * @param {Function} [opts.random] - () => [0, 1)
 * @returns {{cask: Object, dagster: Object, users: Object, remediations: Object}}
 */
export function createServices(config, opts = {}) {
  const cask = opts.cask || createCaskClient(config);
  const dagster = opts.dagster || createDagsterClient(config);
  const users = opts.users || createUserResolver(config);
  const remediations = createRemediationService({
    config, cask, dagster, logger, now: opts.now, random: opts.random
  });
  return { cask, dagster, users, remediations };
}

/**
 * Creates the Express application: the REST API at /api/remediations (when
 * API_KEYS has clients) and the MCP endpoint at /mcp (when MCP_ENABLED).
 *
 * @param {Object} config - loadConfig() result
 * @param {Object} [opts={}] - createServices() opts, plus fetch (MCP URL sources)
 * @returns {import('express').Application}
 */
export function createApp(config, opts = {}) {
  const services = createServices(config, opts);
  const app = express();
  app.locals.services = services;

  app.get('/health', (req, res) => res.json({ ok: true }));

  if (config.server.clients.length) {
    app.use('/api/remediations', remediationsController({
      config,
      auth: createAuth(config, { users: services.users }),
      remediations: services.remediations
    }));
  }

  if (config.mcp.enabled) {
    app.use('/mcp', mcpRoute({
      config,
      users: services.users,
      cask: services.cask,
      remediations: services.remediations,
      fetch: opts.fetch
    }));
  }

  app.use((err, req, res, next) => {
    logger.error('unhandled error', { error: err.message });
    if (!res.headersSent) {
      res.status(err.status && err.status < 500 ? err.status : 500).json({ error: err.status && err.status < 500 ? err.message : 'internal server error' });
    }
  });

  return app;
}
