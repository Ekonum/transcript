import { test } from 'node:test';
import assert from 'node:assert/strict';
import { archiver, joindre } from '../src/archivage.js';

test('l’archive reçoit le fichier assemblé intact sans second encodage', async () => {
  const previousFetch = globalThis.fetch;
  const previousWorker = globalThis.Worker;
  const previousStorage = Object.getOwnPropertyDescriptor(navigator, 'storage');
  const requests = [];
  try {
    Object.defineProperty(navigator, 'storage', { configurable: true, value: {
      getDirectory: async () => { throw new Error('Un assemblage n’a pas besoin de stockage temporaire'); },
    } });
    globalThis.Worker = class { constructor() { throw new Error('Un deuxième encodage a démarré'); } };
    globalThis.fetch = async (url, options) => {
      requests.push({ url, ...options });
      if (options.method === 'POST') return Response.json({ morceau: 1024, upload_id: 'merged' });
      return Response.json({ recu: options.body.size, total: options.body.size, termine: true });
    };
    const merged = new File(['audio assemblé'], 'réunion.m4a', { type: 'audio/mp4' });
    merged.mergedParts = [new File(['a'], 'a.m4a'), new File(['b'], 'b.m4a')];
    await archiver({ fichier: merged, cible: { cle: 'test', jobId: 7 }, audio: true });
    assert.deepEqual(requests.map((r) => r.method), ['POST', 'PUT']);
    assert.equal(JSON.parse(requests[0].body).taille, merged.size);
    assert.equal(await requests[1].body.text(), await merged.text());
  } finally {
    globalThis.fetch = previousFetch;
    globalThis.Worker = previousWorker;
    if (previousStorage) Object.defineProperty(navigator, 'storage', previousStorage);
    else delete navigator.storage;
  }
});

test('un refus du stockage local est signalé et ne bloque pas la réunion suivante', async () => {
  const previousFetch = globalThis.fetch;
  const previousStorage = Object.getOwnPropertyDescriptor(navigator, 'storage');
  const requests = [];
  try {
    Object.defineProperty(navigator, 'storage', { configurable: true, value: {
      getDirectory: async () => { throw new DOMException('Permission denied', 'NotAllowedError'); },
    } });
    globalThis.fetch = async (url, options) => {
      requests.push({ url, ...options });
      if (url === '/api/client-errors') return new Response(null, { status: 204 });
      if (options.method === 'PUT') {
        return Response.json({ recu: options.body.size, total: options.body.size, termine: true });
      }
      return Response.json({ morceau: 1024 });
    };
    const video = new File(['vidéo'], 'réunion.mp4', { type: 'video/mp4' });
    const audio = new File(['audio'], 'réunion.m4a', { type: 'audio/mp4' });
    await Promise.all([joindre(7, video, false), joindre(8, audio, true)]);
    assert.deepEqual(requests.map((request) => request.url), [
      '/api/client-errors', '/api/client-errors', '/api/jobs/8/video', '/api/jobs/8/video?debut=0',
    ]);
    assert.deepEqual(JSON.parse(requests[0].body), {
      job_id: 7, stage: 'archivage', message: 'NotAllowedError: Permission denied',
    });
    assert.deepEqual(JSON.parse(requests[1].body), {
      job_id: 8, stage: 'compression', message: 'NotAllowedError: Permission denied',
    });
    assert.equal(await requests[3].body.text(), 'audio');
    // Rogné, l’audio ne doit jamais partir entier pour contourner l’échec.
    await archiver({ fichier: audio, trim: { start: 1, end: 2 }, cible: { jobId: 9 }, audio: true });
    assert.deepEqual(requests.slice(4).map((request) => request.url), ['/api/client-errors']);
  } finally {
    globalThis.fetch = previousFetch;
    if (previousStorage) Object.defineProperty(navigator, 'storage', previousStorage);
    else delete navigator.storage;
  }
});
