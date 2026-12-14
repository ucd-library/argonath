import { createRemoteJWKSet, decodeJwt, jwtVerify } from 'jose';

/**
 * An error resolving who the caller is.
 */
export class UserError extends Error {
  /**
   * @param {string} message
   */
  constructor(message) {
    super(message);
    this.name = 'UserError';
  }
}

/**
 * Creates a resolver that works out the cask username of the user a request is for.
 *
 * REST clients forward the user's Keycloak access token in X-User-Token (the
 * Samwise Open WebUI tool sends its __oauth_token__); MCP clients send it as
 * their bearer token. Tokens may come from any realm in config.auth.trusted:
 * the (unverified) iss claim picks the realm, the token is verified against
 * that realm's JWKS, and its azp must be one of that realm's clients (any
 * client when the realm's list is empty). The token's preferred_username is used, which is the same username the argonath gateway
 * gives cask, so workspace folders and ACL grants line up with what the user
 * sees when they log in there. When no token is available and
 * ALLOW_EMAIL_FALLBACK is on, the local part of the (trusted, API-key
 * protected) email is used instead; MCP never passes an email.
 *
 * @param {Object} config - loadConfig() result
 * @param {Object} [opts={}]
 * @param {Function} [opts.verify] - (token, trusted) => Promise<claims>, replaces JWKS
 *   verification (tests); trusted is the config.auth.trusted entry for the token's issuer
 * @returns {{resolve: Function}}
 */
export function createUserResolver(config, opts = {}) {
  const jwksByIssuer = new Map();

  /**
   * Returns the (lazily created, cached) JWKS for a trusted issuer.
   *
   * @param {string} issuer
   * @returns {Function} jose key set
   */
  function jwksFor(issuer) {
    if (!jwksByIssuer.has(issuer)) {
      jwksByIssuer.set(issuer, createRemoteJWKSet(new URL(`${issuer}/protocol/openid-connect/certs`)));
    }
    return jwksByIssuer.get(issuer);
  }

  /**
   * Finds the trusted realm a token claims to come from, without verifying it;
   * verification against that realm's keys happens next.
   *
   * @param {string} token
   * @returns {{issuer: string, clientIds: string[]}}
   * @throws {UserError} when the token isn't a JWT or its issuer isn't trusted
   */
  function trustedFor(token) {
    let iss;
    try {
      iss = decodeJwt(token).iss;
    } catch (e) {
      throw new UserError(`invalid user token: ${e.message}`);
    }
    const trusted = config.auth.trusted.find(t => t.issuer === String(iss || '').replace(/\/+$/, ''));
    if (!trusted) throw new UserError(`user token was issued by an untrusted realm: ${iss}`);
    return trusted;
  }

  const verify = opts.verify ||
    (async (token, trusted) => (await jwtVerify(token, jwksFor(trusted.issuer), { issuer: trusted.issuer })).payload);

  return {
    /**
     * Resolves the caller.
     *
     * @param {Object} ropts
     * @param {string} [ropts.token] - Keycloak access token
     * @param {string} [ropts.email] - user's email, from Open WebUI
     * @returns {Promise<{username: string, email: string|null, source: string}>}
     * @throws {UserError} when no identity can be established
     */
    async resolve(ropts = {}) {
      const email = ropts.email || null;
      if (ropts.token) {
        const trusted = trustedFor(ropts.token);
        let claims;
        try {
          claims = await verify(ropts.token, trusted);
        } catch (e) {
          throw new UserError(`invalid user token: ${e.message}`);
        }
        const azp = claims.azp || claims.client_id;
        if (trusted.clientIds.length && !trusted.clientIds.includes(azp)) {
          throw new UserError(`user token was issued to an unexpected client: ${azp} (realm ${trusted.issuer})`);
        }
        const username = claims[config.auth.usernameClaim];
        if (!username) throw new UserError(`user token has no ${config.auth.usernameClaim} claim`);
        return { username: String(username), email: claims.email || email, source: 'token' };
      }

      if (config.auth.allowEmailFallback && email && email.includes('@')) {
        return { username: email.split('@')[0].toLowerCase(), email, source: 'email' };
      }
      throw new UserError('no user token was provided; sign in again and retry');
    }
  };
}
