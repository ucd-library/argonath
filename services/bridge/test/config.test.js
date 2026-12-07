import { test, describe } from 'node:test';
import assert from 'node:assert/strict';
import { loadConfig, parseTrusted } from '../src/lib/config.js';

describe('trusted keycloak realms', () => {
  test('parses issuer=clients entries', () => {
    assert.deepEqual(
      parseTrusted('https://kc.example.edu/realms/internal/=samwise|ollama, https://kc.example.edu/realms/other=foo'),
      [
        { issuer: 'https://kc.example.edu/realms/internal', clientIds: ['samwise', 'ollama'] },
        { issuer: 'https://kc.example.edu/realms/other', clientIds: ['foo'] }
      ]
    );
  });

  test('an empty client list means any client', () => {
    assert.deepEqual(parseTrusted('https://kc.example.edu/realms/x='), [
      { issuer: 'https://kc.example.edu/realms/x', clientIds: [] }
    ]);
  });

  test('rejects malformed entries and duplicate issuers', () => {
    assert.throws(() => parseTrusted('samwise'), /issuer=client1/);
    assert.throws(() => parseTrusted('not-a-url=samwise'), /issuer=client1/);
    assert.throws(() => parseTrusted('https://kc/realms/x=a,https://kc/realms/x/=b'), /twice/);
  });

  test('defaults to the internal realm and the samwise client', () => {
    assert.deepEqual(loadConfig({ env: {}, requireClients: false }).auth.trusted, [
      { issuer: 'https://auth.library.ucdavis.edu/realms/internal', clientIds: ['samwise'] }
    ]);
  });

  test('KEYCLOAK_ISSUER and KEYCLOAK_CLIENT_IDS still describe a single realm', () => {
    const env = { KEYCLOAK_ISSUER: 'https://kc.example.edu/realms/r/', KEYCLOAK_CLIENT_IDS: 'a,b' };
    assert.deepEqual(loadConfig({ env, requireClients: false }).auth.trusted, [
      { issuer: 'https://kc.example.edu/realms/r', clientIds: ['a', 'b'] }
    ]);
    const any = loadConfig({ env: { KEYCLOAK_CLIENT_IDS: '' }, requireClients: false }).auth.trusted;
    assert.deepEqual(any[0].clientIds, []);
  });

  test('KEYCLOAK_TRUSTED wins over KEYCLOAK_ISSUER', () => {
    const env = { KEYCLOAK_TRUSTED: 'https://kc.example.edu/realms/a=x', KEYCLOAK_ISSUER: 'https://kc.example.edu/realms/b' };
    assert.deepEqual(loadConfig({ env, requireClients: false }).auth.trusted.map(t => t.issuer), [
      'https://kc.example.edu/realms/a'
    ]);
  });
});
