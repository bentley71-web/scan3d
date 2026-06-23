// capture.js — guided multi-angle camera capture for the 3D scanner.
// Exports:
//   startCapture(videoEl, overlayEl, existingImages?) -> Promise<{ images: Blob[], prompt: string }>
//   stopCapture() -> void   (releases the camera stream)

const BG_REMOVAL_CDN = "https://cdn.jsdelivr.net/npm/@imgly/background-removal@1.5.5/+esm";

// Required shot sequence. Min 3 to finish, 5 is the target.
// First four (front/right/back/left) are the canonical views the multi-view
// model consumes (mapped by index in the bridge). The rest are extra detection
// points for a more thorough capture.
const ANGLES = [
  { key: "front", label: "正面",   hint: "對準物品的正面" },
  { key: "right", label: "右側",   hint: "轉動以顯示右側" },
  { key: "back",  label: "背面",   hint: "轉動以顯示背面" },
  { key: "left",  label: "左側",   hint: "轉動以顯示左側" },
  { key: "fr",    label: "右前方", hint: "轉到右前方約 45°" },
  { key: "br",    label: "右後方", hint: "轉到右後方約 45°" },
  { key: "bl",    label: "左後方", hint: "轉到左後方約 45°" },
  { key: "fl",    label: "左前方", hint: "轉到左前方約 45°" },
  { key: "top",   label: "頂部",   hint: "向下俯拍頂部" },
];
const MIN_SHOTS = 4;

// Quality thresholds (tuned for a downscaled grayscale frame).
const MIN_LUMA = 40;        // 0..255 average; below = too dark
const MIN_SHARPNESS = 60;   // Laplacian variance; below = too blurry
const QC_WIDTH = 320;       // downscale width for quality analysis

let activeStream = null;
let bgRemover = null;       // resolved @imgly removeBackground fn, or null if unavailable
let bgRemovalTried = false;

export function stopCapture() {
  if (activeStream) {
    activeStream.getTracks().forEach((t) => t.stop());
    activeStream = null;
  }
}

export function startCapture(videoEl, overlayEl, existingImages = []) {
  return new Promise(async (resolve, reject) => {
    const images = existingImages.slice();

    let currentFacing = "environment";
    async function openCamera(facing) {
      // Acquire the new stream first, then release the old one, so a failed
      // switch (e.g. no front camera) doesn't leave a black screen.
      const stream = await navigator.mediaDevices.getUserMedia({
        video: { facingMode: { ideal: facing }, width: { ideal: 1920 }, height: { ideal: 1080 } },
        audio: false,
      });
      if (activeStream) activeStream.getTracks().forEach((t) => t.stop());
      activeStream = stream;
      videoEl.srcObject = stream;
      videoEl.setAttribute("playsinline", "");
      videoEl.muted = true;
      try { await videoEl.play(); } catch { /* autoplay may need a tap; harmless here */ }
    }
    try {
      await openCamera(currentFacing);
    } catch (err) {
      reject(Object.assign(new Error("camera-permission-denied"), { code: "PERMISSION", cause: err }));
      return;
    }

    // Hidden canvas reused for both quality analysis and full-frame grabs.
    const work = document.createElement("canvas");
    const wctx = work.getContext("2d", { willReadFrequently: true });

    const ui = buildOverlay(overlayEl);
    let bgSkippedNote = false;

    function refresh() {
      const done = images.length;
      ui.setProgress(done, ANGLES.length);
      const next = ANGLES[Math.min(done, ANGLES.length - 1)];
      ui.setHint(done >= ANGLES.length ? "所有角度都拍好了 — 可以完成" : next.hint);
      ui.setCount(done);
      ui.shutter.disabled = false;
      ui.done.disabled = done < MIN_SHOTS;
      ui.done.textContent = done < MIN_SHOTS
        ? `生成（還差 ${MIN_SHOTS - done} 張）`
        : `生成（${done} 張）`;
    }
    refresh();

    async function captureShot() {
      ui.shutter.disabled = true;
      ui.flash();

      const vw = videoEl.videoWidth || 1280;
      const vh = videoEl.videoHeight || 720;

      const q = analyzeQuality(videoEl, vw, vh, work, wctx);
      if (q.luma < MIN_LUMA) {
        ui.warn("太暗了 — 增加光線後重拍");
        ui.shutter.disabled = false;
        return;
      }
      if (q.sharpness < MIN_SHARPNESS) {
        ui.warn("太模糊了 — 拿穩後重拍");
        ui.shutter.disabled = false;
        return;
      }

      // Full-resolution frame.
      work.width = vw;
      work.height = vh;
      wctx.drawImage(videoEl, 0, 0, vw, vh);
      let blob = await canvasToBlob(work, "image/jpeg", 0.92);

      ui.busy(true);
      const removed = await tryRemoveBackground(blob);
      if (removed) {
        blob = removed;
      } else if (!bgSkippedNote) {
        bgSkippedNote = true;
        ui.note("無法去背 — 使用原始照片");
      }
      ui.busy(false);

      images.push(blob);
      renderThumbs();
      refresh();
    }

    // Rebuild the thumbnail strip from the images array; each thumb has a delete
    // button so the user can drop a shot they don't like.
    function renderThumbs() {
      ui.renderThumbs(images, (idx) => {
        images.splice(idx, 1);
        renderThumbs();
        refresh();
      });
    }
    renderThumbs();

    ui.switchBtn.onclick = async () => {
      currentFacing = currentFacing === "environment" ? "user" : "environment";
      try { await openCamera(currentFacing); }
      catch { ui.warn("無法切換鏡頭"); }
    };

    ui.shutter.onclick = captureShot;
    ui.done.onclick = () => {
      if (images.length < MIN_SHOTS) return;
      resolve({ images, prompt: ui.promptInput.value.trim() });
    };
  });
}

// ---- Quality analysis -------------------------------------------------------

function analyzeQuality(videoEl, vw, vh, canvas, ctx) {
  const w = QC_WIDTH;
  const h = Math.max(1, Math.round((vh / vw) * w));
  canvas.width = w;
  canvas.height = h;
  ctx.drawImage(videoEl, 0, 0, w, h);
  const { data } = ctx.getImageData(0, 0, w, h);

  // Grayscale + average luminance.
  const gray = new Float32Array(w * h);
  let sum = 0;
  for (let i = 0, p = 0; i < data.length; i += 4, p++) {
    const g = 0.299 * data[i] + 0.587 * data[i + 1] + 0.114 * data[i + 2];
    gray[p] = g;
    sum += g;
  }
  const luma = sum / (w * h);

  // Laplacian-variance sharpness estimate (4-neighbour kernel).
  let lapSum = 0, lapSqSum = 0, n = 0;
  for (let y = 1; y < h - 1; y++) {
    for (let x = 1; x < w - 1; x++) {
      const idx = y * w + x;
      const lap = 4 * gray[idx] - gray[idx - 1] - gray[idx + 1] - gray[idx - w] - gray[idx + w];
      lapSum += lap;
      lapSqSum += lap * lap;
      n++;
    }
  }
  const mean = lapSum / n;
  const sharpness = lapSqSum / n - mean * mean;
  return { luma, sharpness };
}

// ---- Background removal (graceful) -----------------------------------------

async function tryRemoveBackground(blob) {
  if (bgRemover === null && bgRemovalTried) return null; // already known-unavailable
  if (!bgRemover) {
    bgRemovalTried = true;
    try {
      const mod = await import(/* @vite-ignore */ BG_REMOVAL_CDN);
      bgRemover = mod.removeBackground || mod.default?.removeBackground || mod.default;
      if (typeof bgRemover !== "function") { bgRemover = null; return null; }
    } catch {
      bgRemover = null;
      return null;
    }
  }
  try {
    const out = await bgRemover(blob); // returns a Blob (PNG with alpha)
    return out instanceof Blob ? out : null;
  } catch {
    return null;
  }
}

// ---- Helpers ---------------------------------------------------------------

function canvasToBlob(canvas, type, quality) {
  return new Promise((res) => canvas.toBlob((b) => res(b), type, quality));
}

// ---- Overlay UI (SVG ring, ghost box, controls) ----------------------------

function buildOverlay(overlayEl) {
  overlayEl.innerHTML = `
    <div class="cap-ghost" aria-hidden="true">
      <svg viewBox="0 0 100 100" preserveAspectRatio="none">
        <rect x="14" y="14" width="72" height="72" rx="6"
          fill="none" stroke="rgba(255,255,255,.55)" stroke-width="0.7"
          stroke-dasharray="6 4" vector-effect="non-scaling-stroke"/>
      </svg>
      <span class="cap-ghost-corner tl"></span><span class="cap-ghost-corner tr"></span>
      <span class="cap-ghost-corner bl"></span><span class="cap-ghost-corner br"></span>
    </div>

    <div class="cap-hint" data-hint>對準物品的正面</div>
    <div class="cap-toast" data-toast hidden></div>
    <div class="cap-flash" data-flash></div>

    <div class="cap-ring" aria-hidden="true">
      <svg viewBox="0 0 44 44">
        <circle cx="22" cy="22" r="19" fill="none" stroke="rgba(255,255,255,.16)" stroke-width="3"/>
        <circle data-ring cx="22" cy="22" r="19" fill="none" stroke="var(--brand)" stroke-width="3"
          stroke-linecap="round" stroke-dasharray="119.4" stroke-dashoffset="119.4"
          transform="rotate(-90 22 22)"/>
      </svg>
      <span data-count class="cap-ring-count">0</span>
    </div>

    <div class="cap-thumbs" data-thumbs></div>

    <div class="cap-prompt">
      <input data-prompt type="text" placeholder="描述物品（選填）— 例如：紅色陶瓷馬克杯" />
    </div>

    <div class="cap-controls">
      <button class="cap-switch" data-switch aria-label="切換鏡頭">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">
          <path d="M3 8a2 2 0 0 1 2-2h2l1.5-2h7L17 6h2a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8z"/>
          <path d="M9.6 13a2.5 2.5 0 0 1 4.2-1.8M14.4 13a2.5 2.5 0 0 1-4.2 1.8"/>
          <path d="M13.8 10.4v1.6h-1.6M10.2 15.6v-1.6h1.6"/>
        </svg>
      </button>
      <button class="cap-shutter" data-shutter aria-label="拍攝"><span></span></button>
      <button class="cap-done" data-done disabled>生成</button>
    </div>
  `;

  const ring = overlayEl.querySelector("[data-ring]");
  const RING_LEN = 2 * Math.PI * 19; // 119.38
  const toast = overlayEl.querySelector("[data-toast]");
  let toastTimer = null;

  return {
    shutter: overlayEl.querySelector("[data-shutter]"),
    done: overlayEl.querySelector("[data-done]"),
    switchBtn: overlayEl.querySelector("[data-switch]"),
    promptInput: overlayEl.querySelector("[data-prompt]"),
    setProgress(done, total) {
      const frac = Math.min(1, done / total);
      ring.setAttribute("stroke-dashoffset", String(RING_LEN * (1 - frac)));
    },
    setCount(n) { overlayEl.querySelector("[data-count]").textContent = String(n); },
    setHint(text) { overlayEl.querySelector("[data-hint]").textContent = text; },
    renderThumbs(blobs, onDelete) {
      const c = overlayEl.querySelector("[data-thumbs]");
      c.innerHTML = "";
      blobs.forEach((b, i) => {
        const wrap = document.createElement("div");
        wrap.className = "thumb";
        const img = document.createElement("img");
        img.src = URL.createObjectURL(b);
        const del = document.createElement("button");
        del.className = "thumb-del";
        del.type = "button";
        del.setAttribute("aria-label", "刪除這張");
        del.textContent = "×";
        del.onclick = () => onDelete(i);
        wrap.appendChild(img);
        wrap.appendChild(del);
        c.appendChild(wrap);
      });
    },
    flash() {
      const f = overlayEl.querySelector("[data-flash]");
      f.classList.remove("on"); void f.offsetWidth; f.classList.add("on");
    },
    warn(msg) { this._toast(msg, "warn"); },
    note(msg) { this._toast(msg, "note"); },
    busy(on) { overlayEl.classList.toggle("cap-working", on); },
    _toast(msg, kind) {
      toast.textContent = msg;
      toast.dataset.kind = kind;
      toast.hidden = false;
      clearTimeout(toastTimer);
      toastTimer = setTimeout(() => { toast.hidden = true; }, 2600);
    },
  };
}
