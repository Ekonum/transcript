import { test } from 'node:test';
import assert from 'node:assert/strict';
import { envoyerMorceaux } from '../src/archivage.js';

test('un acquittement partiel reprend dans le morceau et conserve tout le fichier', async (t) => {
  const uploaded = [];
  let content = '';
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    const bytes = await options.body.text();
    uploaded.push([url, bytes]);
    content += uploaded.length === 1 ? bytes.slice(0, 2) : bytes;
    return Response.json({ recu: content.length, total: 8, termine: content.length === 8 });
  });
  const progress = [];
  await envoyerMorceaux(7, new Blob(['abcdefgh']), 4, (value) => progress.push(value), 'upload-1');
  assert.equal(content, 'abcdefgh');
  assert.deepEqual(uploaded.map(([, body]) => body), ['abcd', 'cdef', 'gh']);
  assert.deepEqual(progress, [0.25, 0.75, 1]);
});

test('une réponse finale perdue relit le reçu sans renvoyer le fichier', async (t) => {
  const requests = [];
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    requests.push([url, options.method]);
    if (options.method === 'PUT') throw new TypeError('NetworkError');
    return Response.json({ recu: 4, total: 4, termine: true });
  });
  const progress = [];
  await envoyerMorceaux(7, new Blob(['abcd']), 4, (value) => progress.push(value), 'upload-1');
  assert.deepEqual(requests, [['/api/jobs/7/video?debut=0', 'PUT'], ['/api/jobs/7/video/progress', 'POST']]);
  assert.deepEqual(progress, [1]);
});

test('un envoi remplacé est arrêté sans toucher au nouveau fichier', async (t) => {
  const methods = [];
  t.mock.method(globalThis, 'fetch', async (_url, options) => {
    methods.push(options.method);
    assert.equal(options.headers['X-Archive-Upload'], 'ancien');
    return Response.json({ detail: 'Un nouvel envoi a remplacé celui-ci.' }, { status: 409 });
  });
  await assert.rejects(envoyerMorceaux(5, new Blob(['abcd']), 4, () => {}, 'ancien'), /remplacé/);
  assert.deepEqual(methods, ['PUT', 'POST']);
});

test('une taille totale sans confirmation finale ne termine pas le transfert', async (t) => {
  t.mock.method(globalThis, 'setTimeout', (callback) => { callback(); });
  t.mock.method(globalThis, 'fetch', async () => Response.json({ recu: 4, total: 4, termine: false }));
  const progress = [];
  await assert.rejects(envoyerMorceaux(5, new Blob(['abcd']), 4, (value) => progress.push(value), 'upload'), /confirmé/);
  assert.deepEqual(progress, []);
});
