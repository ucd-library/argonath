import { test, describe } from 'node:test';
import assert from 'node:assert/strict';
import {
  slugify, pdfFilename, requestTimestamp, parseRequestTimestamp, newRequestId, isRequestId,
  requestIdDate, isSafeUsername, requestPaths, encodePath
} from '../src/lib/paths.js';

describe('paths', () => {
  test('slugify and pdfFilename', () => {
    assert.equal(slugify('Annual Report (2024)'), 'annual-report-2024');
    assert.equal(slugify('Résumé'), 'resume');
    assert.equal(slugify('***'), 'file');
    assert.equal(pdfFilename('Annual Report.PDF'), 'annual-report.pdf');
    assert.equal(pdfFilename(''), 'document.pdf');
  });

  test('request timestamps round trip', () => {
    const d = new Date('2026-11-17T20:15:30.123Z');
    assert.equal(requestTimestamp(d), '20261117T201530');
    assert.equal(parseRequestTimestamp('20261117T201530').toISOString(), '2026-11-17T20:15:30.000Z');
    assert.equal(parseRequestTimestamp('nope'), null);
  });

  test('request ids', () => {
    const id = newRequestId({ date: new Date('2026-11-17T20:15:30Z'), random: () => 0.5 });
    assert.equal(id, 'remediation-20261117T201530-iiii');
    assert.ok(isRequestId(id));
    assert.ok(!isRequestId('remediation-20261117T201530-II'));
    assert.ok(!isRequestId('../x'));
    assert.equal(requestIdDate(id).toISOString(), '2026-11-17T20:15:30.000Z');
  });

  test('usernames', () => {
    assert.ok(isSafeUsername('jdoe'));
    assert.ok(isSafeUsername('j.doe@ucdavis.edu'));
    assert.ok(!isSafeUsername('../root'));
    assert.ok(!isSafeUsername('a/b'));
    assert.ok(!isSafeUsername(''));
  });

  test('requestPaths lays a request out in the user\'s workspace', () => {
    const p = requestPaths({
      username: 'jdoe',
      id: 'remediation-20261117T201530-abcd',
      filenames: ['Annual Report.pdf', 'annual report.pdf', 'Other.pdf']
    });
    assert.equal(p.folder, '/workspace/jdoe/remediation-20261117T201530-abcd');
    assert.equal(p.requestJson, `${p.folder}/request.json`);
    assert.deepEqual(p.items.map(i => i.item), ['annual-report', 'annual-report-2', 'other']);
    assert.equal(p.items[1].inputPath, `${p.folder}/input/annual-report-2.pdf`);
    assert.equal(p.items[1].outputPath, `${p.folder}/output/annual-report-2.pdf`);
    assert.equal(p.output, `${p.folder}/output`);
  });

  test('requestPaths refuses unsafe input', () => {
    assert.throws(() => requestPaths({ username: '..', id: 'remediation-20261117T201530-abcd' }));
    assert.throws(() => requestPaths({ username: 'jdoe', id: '../../etc' }));
  });

  test('encodePath', () => {
    assert.equal(encodePath('/a b/c#d'), '/a%20b/c%23d');
  });
});
