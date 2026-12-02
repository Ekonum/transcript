import { useEffect, useState } from 'react';
import { api } from './api.js';
import { identifier, sonderDuree } from './sonde.js';
import { fileKey, uniqueFiles } from './organizer.js';

const stableFiles = new WeakSet();
const pendingReads = new WeakMap();

export async function snapshotFile(file) {
  if (file.remote || file.size > 400 * 1024 * 1024 || stableFiles.has(file)) return file;
  const pending = pendingReads.get(file);
  if (pending) return pending;
  // La lecture détache les octets du disque. Une fois la sonde terminée,
  // le fichier de la file peut libérer cette copie, même s’il attend encore.
  const read = file.arrayBuffer().then((bytes) => {
    const stable = new File([bytes], file.name, { type: file.type, lastModified: file.lastModified });
    if (file.mergedParts) stable.mergedParts = file.mergedParts;
    if (file.audioParts) stable.audioParts = file.audioParts;
    if (file.draftState) stable.draftState = file.draftState;
    stableFiles.add(stable);
    return stable;
  }).finally(() => pendingReads.delete(file));
  pendingReads.set(file, read);
  return read;
}

export function meetingMoment(file, duration) {
  const recorded = file.remote?.meetingDate;
  const date = recorded ? new Date(recorded.replace(' ', 'T')) : null;
  return date && Number.isFinite(date.getTime()) ? date.toISOString()
    : new Date((file.lastModified || Date.now()) - duration * 1000).toISOString();
}

/** Une seule recherche par fichier, partagée entre l'écran et la file.
 *  Une recherche d'avance à la fois ; aucune transcription ni publication.
 *  Les copies média sont libérées après la sonde, seul le contexte reste. */
export function createPreparer({ snapshot, durationOf, identify, settings, momentOf = meetingMoment }) {
  const entries = new Map();
  const listeners = new Set();
  let waiting = [];
  let running = false;
  const notify = () => listeners.forEach((callback) => callback());
  function prepare(file, options = {}) {
    const key = fileKey(file);
    const existing = entries.get(key);
    if (existing && (!options.moment || !existing.moment || options.moment === existing.moment) &&
        !(options.retry && existing.status === 'error')) return existing.promise;
    const entry = { status: 'running', phase: 'extrait', duration: options.duration, moment: options.moment };
    entries.set(key, entry);
    entry.promise = (async () => {
      try {
        const stable = await snapshot(file);
        entry.duration ??= await durationOf(stable);
        entry.moment ||= momentOf(file, entry.duration);
        const config = await settings();
        entry.result = await identify(stable, { audio: config.audio,
          fenetre: config.probe?.window_seconds || 300, duree: entry.duration, moment: entry.moment,
          surPhase: (phase) => { entry.phase = phase; notify(); },
        });
        entry.status = 'ready';
        return { ...entry.result, moment: entry.moment, duration: entry.duration };
      } catch (error) {
        entry.status = 'error';
        entry.error = error.message || 'Recherche indisponible.';
        throw error;
      } finally { notify(); }
    })();
    notify();
    return entry.promise;
  }
  async function pump() {
    if (running) return;
    running = true;
    try {
      while (waiting.length) {
        const next = waiting.shift();
        if (!entries.has(fileKey(next))) await prepare(next).catch(() => {});
      }
    } finally { running = false; }
  }
  return {
    prepare,
    export(files) {
      return files.map((file) => ({ key: fileKey(file), entry: entries.get(fileKey(file)) }))
        .filter(({ entry }) => entry?.status === 'ready')
        .map(({ key, entry }) => ({ key, duration: entry.duration, moment: entry.moment, result: entry.result }));
    },
    restore(saved = []) {
      for (const item of saved) {
        // Le contexte est réutilisable, le dépôt dans Odoo demande un choix actuel.
        const result = { ...item.result, investigation: item.result?.investigation
          ? { ...item.result.investigation, auto: false } : undefined };
        entries.set(item.key, { ...item, result, status: 'ready',
          promise: Promise.resolve({ ...result, duration: item.duration, moment: item.moment }) });
      }
      notify();
    },
    schedule(files) { waiting = uniqueFiles(files).filter((file) => !file.remote); void pump(); },
    get(file) { return file ? entries.get(fileKey(file)) : null; },
    subscribe(callback) { listeners.add(callback); return () => listeners.delete(callback); },
  };
}

export const preparation = createPreparer({ snapshot: snapshotFile, durationOf: sonderDuree,
  identify: identifier, settings: api.settings });

export function usePreparation(file) {
  const [, refresh] = useState(0);
  useEffect(() => preparation.subscribe(() => refresh((n) => n + 1)), []);
  return preparation.get(file);
}

export function preparationLabel(state) {
  return !state ? 'Contexte à préparer' : state.status === 'ready' ? 'Contexte prêt'
    : state.status === 'error' ? 'Contexte indisponible — saisie manuelle possible'
      : state.phase === 'extrait' ? 'Préparation du contexte…' : 'Recherche du contexte…';
}
