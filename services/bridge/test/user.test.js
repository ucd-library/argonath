import { test, describe } from 'node:test';
import assert from 'node:assert/strict';
import { createUserResolver, UserError } from '../src/lib/user.js';
import { testConfig } from './helpers/fakes.js';

const INTERNAL = 'https://auth.library.ucdavis.edu/realms/internal';
const OTHER = 'https://auth.example.edu/realms/other';

/**
 * Builds an unsigned JWT string carrying the given claims; only its payload is
 * read before the (stubbed) verification step.
 *
 * @param {Object} claims
 * @returns {string}
 */
function jwt(claims) {
  const part = obj => Buffer.from(JSON.stringify(obj)).toString('base64url');
  return `${part({ alg: 'none' })}.${part(claims)}.sig`;
}

/**
 * A verify() stub that trusts the token's own (unsigned) payload and records
 * the realm it was asked to verify against.
 *
 * @param {Array} [seen] - receives the trusted entry of each call
 * @returns {Function}
 */
function payloadOf(seen = []) {
  return async (token, trusted) => {
    seen.push(trusted);
    return JSON.parse(Buffer.from(token.split('.')[1], 'base64url').toString());
  };
}

describe('user resolver', () => {
  test('uses preferred_username from a verified token', async () => {
    const users = createUserResolver(testConfig(), { verify: payloadOf() });
    const token = jwt({ iss: INTERNAL, azp: 'samwise', preferred_username: 'jdoe', email: 'jdoe@ucdavis.edu' });
    assert.deepEqual(await users.resolve({ token }), { username: 'jdoe', email: 'jdoe@ucdavis.edu', source: 'token' });
  });

  test('rejects tokens for other clients', async () => {
    const users = createUserResolver(testConfig(), { verify: payloadOf() });
    const token = jwt({ iss: INTERNAL, azp: 'other', preferred_username: 'jdoe' });
    await assert.rejects(users.resolve({ token }), /unexpected client: other/);
  });

  test('rejects tokens that fail verification', async () => {
    const users = createUserResolver(testConfig(), { verify: async () => { throw new Error('bad signature'); } });
    await assert.rejects(users.resolve({ token: jwt({ iss: INTERNAL }) }), /invalid user token/);
  });

  test('rejects tokens that are not JWTs', async () => {
    const users = createUserResolver(testConfig(), { verify: payloadOf() });
    await assert.rejects(users.resolve({ token: 'not-a-jwt' }), /invalid user token/);
  });

  test('accepts each trusted realm with its own clients', async () => {
    const seen = [];
    const config = testConfig({ KEYCLOAK_TRUSTED: `${INTERNAL}=samwise|ollama,${OTHER}=foo` });
    const users = createUserResolver(config, { verify: payloadOf(seen) });

    const a = await users.resolve({ token: jwt({ iss: INTERNAL, azp: 'ollama', preferred_username: 'jdoe' }) });
    const b = await users.resolve({ token: jwt({ iss: OTHER, azp: 'foo', preferred_username: 'asmith' }) });
    assert.equal(a.username, 'jdoe');
    assert.equal(b.username, 'asmith');
    assert.deepEqual(seen.map(t => t.issuer), [INTERNAL, OTHER]);
  });

  test('rejects a client trusted only in a different realm', async () => {
    const config = testConfig({ KEYCLOAK_TRUSTED: `${INTERNAL}=samwise,${OTHER}=foo` });
    const users = createUserResolver(config, { verify: payloadOf() });
    const token = jwt({ iss: OTHER, azp: 'samwise', preferred_username: 'jdoe' });
    await assert.rejects(users.resolve({ token }), UserError);
  });

  test('rejects untrusted issuers before verifying', async () => {
    const seen = [];
    const users = createUserResolver(testConfig(), { verify: payloadOf(seen) });
    const token = jwt({ iss: 'https://evil.example.com/realms/x', azp: 'samwise', preferred_username: 'jdoe' });
    await assert.rejects(users.resolve({ token }), /untrusted realm/);
    assert.equal(seen.length, 0);
  });

  test('a realm with no clients listed accepts any client', async () => {
    const users = createUserResolver(testConfig({ KEYCLOAK_TRUSTED: `${OTHER}=` }), { verify: payloadOf() });
    const token = jwt({ iss: OTHER, azp: 'anything', preferred_username: 'jdoe' });
    assert.equal((await users.resolve({ token })).username, 'jdoe');
  });

  test('email fallback only when enabled', async () => {
    const off = createUserResolver(testConfig(), { verify: payloadOf() });
    await assert.rejects(off.resolve({ email: 'JDoe@ucdavis.edu' }), UserError);

    const on = createUserResolver(testConfig({ ALLOW_EMAIL_FALLBACK: 'true' }), { verify: payloadOf() });
    assert.equal((await on.resolve({ email: 'JDoe@ucdavis.edu' })).username, 'jdoe');
  });
});
