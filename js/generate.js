// generate.js — in-browser generation via a Hugging Face Space (no server).
// Uses @gradio/client directly from the browser so the whole app can be hosted
// as a static site (e.g. GitHub Pages) with zero backend.
// Exports: runJob(images, prompt, onProgress) -> Promise<{ uuid, glbBlob }>

const HF_SPACE = "tencent/Hunyuan3D-2mv";   // multi-view model
const PRIMARY_API = "/generation_all";       // textured (slower, fragile)
const FALLBACK_API = "/shape_generation";     // white mesh (reliable)
const STEPS = 30;
const OCTREE = 256;
const GRADIO_CDN = "https://esm.sh/@gradio/client@1.7.1";

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// Shrink + flatten a captured photo before upload: full-res photos make the
// upload to a flaky free Space time out, and the model downscales internally.
async function downscale(blob, max = 1024, quality = 0.85) {
  const bmp = await createImageBitmap(blob);
  const scale = Math.min(1, max / Math.max(bmp.width, bmp.height));
  const w = Math.round(bmp.width * scale);
  const h = Math.round(bmp.height * scale);
  const canvas = document.createElement("canvas");
  canvas.width = w;
  canvas.height = h;
  const ctx = canvas.getContext("2d");
  ctx.fillStyle = "#ffffff";          // flatten any alpha onto white
  ctx.fillRect(0, 0, w, h);
  ctx.drawImage(bmp, 0, 0, w, h);
  bmp.close();
  return new Promise((res) => canvas.toBlob((b) => res(b), "image/jpeg", quality));
}

// Pull the GLB url out of a gradio result. File/Model3D outputs come back as
// objects with a fetchable `.url`; prefer the last .glb (textured mesh).
function extractGlbUrl(result) {
  const data = (result && result.data) || result;
  const arr = Array.isArray(data) ? data : [data];
  let url = null;
  for (const it of arr) {
    if (!it) continue;
    const candidate = it.url || (typeof it === "string" ? it : null) || (it.value && it.value.url);
    if (typeof candidate === "string" && /\.glb($|\?)/i.test(candidate)) url = candidate;
  }
  return url;
}

export async function runJob(images, prompt, onProgress = () => {}) {
  if (!images || images.length === 0) {
    throw new Error("沒有可用於生成的照片。");
  }

  onProgress({ phase: "submitting", statuses: [], elapsed: 0 });

  const { Client, handle_file } = await import(/* @vite-ignore */ GRADIO_CDN);

  // Downscale all captured photos.
  const small = await Promise.all(images.map((b) => downscale(b)));
  // Capture order from capture.js is front, right, back, left, …
  const file = (i) => (small[i] ? handle_file(small[i]) : null);
  const front = file(0), right = file(1), back = file(2), left = file(3);

  // Connect (free Spaces drop the first connection often).
  let app = null, lastErr = null;
  for (let i = 0; i < 3; i++) {
    try { app = await Client.connect(HF_SPACE); break; }
    catch (e) { lastErr = e; await sleep(3000); }
  }
  if (!app) throw new Error("無法連線生成服務（HF Space）：" + (lastErr && lastErr.message || lastErr));

  const t0 = Date.now();
  onProgress({ phase: "generating", statuses: ["running"], elapsed: 0 });

  // Payload order matches the endpoint signature:
  // caption, image, mv_front, mv_back, mv_left, mv_right, steps, guidance,
  // seed, octree, rembg, num_chunks, randomize_seed
  const payload = [prompt || "", null, front, back, left, right,
                   STEPS, 5.0, 1234, OCTREE, true, 8000, true];

  // Try textured first; fall back to shape-only (its PyMeshLab texture step
  // often throws on the free Space). Retry each once for transient timeouts.
  let url = null, err = null;
  for (const api of [PRIMARY_API, FALLBACK_API]) {
    for (let tr = 0; tr < 2 && !url; tr++) {
      try {
        const result = await app.predict(api, payload);
        url = extractGlbUrl(result);
        if (!url) err = new Error("Space 沒有回傳 GLB");
      } catch (e) {
        err = e;
        await sleep(2000);
      }
    }
    if (url) break;
  }
  if (!url) throw new Error("生成失敗：" + (err && err.message || err));

  onProgress({ phase: "downloading", statuses: [], elapsed: Date.now() - t0 });
  const glbBlob = await (await fetch(url)).blob();
  onProgress({ phase: "done", statuses: [], elapsed: Date.now() - t0 });

  return { uuid: "hf-" + Date.now(), glbBlob };
}
