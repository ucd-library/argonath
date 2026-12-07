import express, { Router } from 'express';
import { StreamableHTTPServerTransport } from '@modelcontextprotocol/sdk/server/streamableHttp.js';
import { createMcpServer } from './tools.js';
import { bearerToken } from '../middleware/auth.js';
import { UserError } from '../lib/user.js';
import { logger } from '../lib/logger.js';

/**
 * The MCP endpoint, mounted at /mcp: stateless Streamable HTTP, one server per
 * request, bound to the user in the Authorization: Bearer <Keycloak access
 * token> header.
 *
 * @param {Object} opts
 * @param {Object} opts.config - loadConfig() result
 * @param {Object} opts.users - createUserResolver() result
 * @param {Object} opts.cask - createCaskClient() result
 * @param {Object} opts.remediations - createRemediationService() result
 * @param {Function} [opts.fetch] - for URL sources, for tests
 * @returns {import('express').Router}
 */
export default function mcpRoute(opts) {
  const { config, users } = opts;
  const router = Router();
  // base64 sources are ~4/3 the PDF size
  const limit = `${Math.ceil(config.server.maxUploadMb * config.server.maxFiles * 1.4) + 1}mb`;

  router.post('/', express.json({ limit }), async (req, res) => {
    let user;
    try {
      user = await users.resolve({ token: bearerToken(req) || null });
    } catch (e) {
      if (!(e instanceof UserError)) logger.error('mcp auth failed', { error: e.message });
      return res.status(401)
        .set('WWW-Authenticate', `Bearer realm="bridge", error="invalid_token"`)
        .json({ jsonrpc: '2.0', error: { code: -32001, message: e.message }, id: null });
    }

    const server = createMcpServer({ ...opts, user, logger });
    const transport = new StreamableHTTPServerTransport({ sessionIdGenerator: undefined, enableJsonResponse: true });
    res.on('close', () => {
      transport.close();
      server.close();
    });
    try {
      await server.connect(transport);
      await transport.handleRequest(req, res, req.body);
    } catch (e) {
      logger.error('mcp request failed', { error: e.message });
      if (!res.headersSent) {
        res.status(500).json({ jsonrpc: '2.0', error: { code: -32603, message: 'internal server error' }, id: null });
      }
    }
  });

  // stateless: no SSE stream to open and no session to end
  router.all('/', (req, res) => {
    res.status(405).set('Allow', 'POST')
      .json({ jsonrpc: '2.0', error: { code: -32000, message: 'method not allowed' }, id: null });
  });

  return router;
}
