// gallery.js — local scan storage over IndexedDB.
//
// SUPABASE SEAM: this whole module is the storage interface. The four public
// functions (saveScan, listScans, getScan, deleteScan) are the seam where a
// Supabase-backed implementation later slots in WITHOUT changing call sites.
// Keep their signatures and return shapes stable:
//   saveScan({ glbBlob, photos, meta }) -> Promise<id>
//   listScans()                         -> Promise<lightweight record[]>
//   getScan(id)                         -> Promise<full record | undefined>
//   deleteScan(id)                      -> Promise<void>

const DB_NAME = 'scanner-gallery';
const DB_VERSION = 1;
const STORE = 'scans';

let dbPromise = null;

function openDB() {
  if (dbPromise) return dbPromise;
  dbPromise = new Promise((resolve, reject) => {
    const req = indexedDB.open(DB_NAME, DB_VERSION);
    req.onupgradeneeded = () => {
      const db = req.result;
      if (!db.objectStoreNames.contains(STORE)) {
        const store = db.createObjectStore(STORE, { keyPath: 'id' });
        store.createIndex('createdAt', 'createdAt');
      }
    };
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
  });
  return dbPromise;
}

// Wrap a single IDBRequest in a Promise.
function reqAsync(request) {
  return new Promise((resolve, reject) => {
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
}

async function withStore(mode, fn) {
  const db = await openDB();
  return new Promise((resolve, reject) => {
    const tx = db.transaction(STORE, mode);
    const store = tx.objectStore(STORE);
    let result;
    Promise.resolve(fn(store)).then((r) => { result = r; }).catch(reject);
    tx.oncomplete = () => resolve(result);
    tx.onerror = () => reject(tx.error);
    tx.onabort = () => reject(tx.error);
  });
}

function uuid() {
  return crypto.randomUUID();
}

// Render the first photo Blob to a small JPEG for the gallery grid. Falls back
// to a plain placeholder canvas when no photo is available or decoding fails.
async function makeThumbnail(photoBlob, size = 256) {
  const canvas = document.createElement('canvas');
  canvas.width = size;
  canvas.height = size;
  const ctx = canvas.getContext('2d');
  ctx.fillStyle = '#14171c';
  ctx.fillRect(0, 0, size, size);

  if (photoBlob) {
    try {
      const bitmap = await createImageBitmap(photoBlob);
      const scale = Math.max(size / bitmap.width, size / bitmap.height);
      const w = bitmap.width * scale;
      const h = bitmap.height * scale;
      ctx.drawImage(bitmap, (size - w) / 2, (size - h) / 2, w, h);
      bitmap.close();
    } catch {
      // keep the placeholder fill
    }
  }

  return new Promise((resolve) =>
    canvas.toBlob((b) => resolve(b), 'image/jpeg', 0.8)
  );
}

/**
 * Persist a scan. Auto-adds id + createdAt and generates a thumbnail.
 * @returns {Promise<string>} the saved record id.
 */
export async function saveScan({ glbBlob, photos = [], meta = {} }) {
  const id = uuid();
  const createdAt = Date.now();
  const thumbnail = await makeThumbnail(photos[0]);

  const record = { id, createdAt, glbBlob, photos, thumbnail, meta };
  await withStore('readwrite', (store) => reqAsync(store.put(record)));
  return id;
}

/**
 * List lightweight records (no GLB) newest-first, cheap for the grid.
 * @returns {Promise<Array<{id, createdAt, thumbnail, meta}>>}
 */
export async function listScans() {
  const records = await withStore('readonly', (store) => reqAsync(store.getAll()));
  return records
    .sort((a, b) => b.createdAt - a.createdAt)
    .map(({ id, createdAt, thumbnail, meta }) => ({ id, createdAt, thumbnail, meta }));
}

/**
 * Fetch the full record including the GLB Blob so Preview can re-render.
 * @returns {Promise<object | undefined>}
 */
export async function getScan(id) {
  return withStore('readonly', (store) => reqAsync(store.get(id)));
}

/**
 * Delete a record by id.
 * @returns {Promise<void>}
 */
export async function deleteScan(id) {
  await withStore('readwrite', (store) => reqAsync(store.delete(id)));
}
