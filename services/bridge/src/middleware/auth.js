import { timingSafeEqual } from 'crypto';
import { UserError } from '../lib/user.js';

/**
 * Constant time string comparison.
 *
 * @param {string} a
 * @param {string} b
 * @returns {boolean}
 */
function safeEqual(a, b) {
  const ab = Buffer.from(String(a));
  const bb = Buffer.from(String(b));
  return ab.length === bb.length && timingSafeEqual(ab, bb);
}

/**
 * Finds the API client a key belongs to.
 *
 * @param {Array<{name: string, key: string}>} clients - config.server.clients
 * @param {string} key - presented key
 * @returns {string|null} the client's name
 */
export function clientForKey(clients, key) {
  if (!key) return null;
  let found = null;
  // check every key so timing doesn't reveal which one matched
  for (const client of clients) {
    if (safeEqual(key, client.key)) found = client.name;
  }
  return found;
}

/**
 * Reads a bearer token from the Authorization header.
 *
 * @param {import('express').Request} req
 * @returns {string}
 */
export function bearerToken(req) {
  const header = req.headers.authorization || '';
  return header.startsWith('Bearer ') ? header.slice(7).trim() : '';
}

/**
 * REST auth middleware factory. Two checks:
 *   1. Authorization: Bearer <client API key> (API_KEYS) — sets req.client.
 *   2. The user the call is for: X-User-Token (Keycloak access token) and/or
 *      X-User-Email, resolved by the user resolver into req.caller.
 *
 * @param {Object} config - loadConfig() result
 * @param {Object} opts
 * @param {Object} opts.users - createUserResolver() result
 * @returns {Function} Express middleware
 */
export default function createAuth(config, opts) {
  const { users } = opts;

  return async (req, res, next) => {
    const client = clientForKey(config.server.clients, bearerToken(req));
    if (!client) return res.status(401).json({ error: 'invalid api key' });
    req.client = client;

    try {
      req.caller = await users.resolve({
        token: req.headers['x-user-token'] || null,
        email: req.headers['x-user-email'] || null
      });
      return next();
    } catch (e) {
      if (e instanceof UserError) return res.status(401).json({ error: e.message });
      return next(e);
    }
  };
}
