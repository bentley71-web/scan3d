// viewer.js — 3D model viewer + multi-format export + share QR
// Imports resolve through the importmap declared in index.html.

import * as THREE from 'three';
import { OrbitControls } from 'three/addons/controls/OrbitControls.js';
import { GLTFLoader } from 'three/addons/loaders/GLTFLoader.js';
import { RoomEnvironment } from 'three/addons/environments/RoomEnvironment.js';
import { GLTFExporter } from 'three/addons/exporters/GLTFExporter.js';
import { OBJExporter } from 'three/addons/exporters/OBJExporter.js';
import { STLExporter } from 'three/addons/exporters/STLExporter.js';

// QR lib is not in the importmap, so this module pins its own CDN ESM build.
const QR_CDN_URL = 'https://esm.sh/qrcode@1.5.4';

// Module-level handle to the live viewer so showModel() can dispose a prior
// session and exportModel()/disposeViewer() can reach the loaded model.
let viewer = null;

function disposeObject(obj) {
  obj.traverse((node) => {
    if (node.isMesh) {
      node.geometry?.dispose();
      const mats = Array.isArray(node.material) ? node.material : [node.material];
      for (const m of mats) {
        if (!m) continue;
        for (const key of Object.keys(m)) {
          const val = m[key];
          if (val && val.isTexture) val.dispose();
        }
        m.dispose();
      }
    }
  });
}

// Recenter the model at the origin and pull the camera back far enough that the
// whole bounding sphere fits the vertical FOV. Mirrors the AABB approach in
// blender_mcp_addon._get_aabb but done with THREE.Box3 on the client.
function frameModel(model, camera, controls) {
  const box = new THREE.Box3().setFromObject(model);
  const size = box.getSize(new THREE.Vector3());
  const center = box.getCenter(new THREE.Vector3());

  model.position.sub(center);

  const maxDim = Math.max(size.x, size.y, size.z) || 1;
  const fitDist = (maxDim / 2) / Math.tan((camera.fov * Math.PI) / 360);
  const dist = fitDist * 1.6;

  camera.near = dist / 100;
  camera.far = dist * 100;
  camera.position.set(dist * 0.6, dist * 0.4, dist);
  camera.lookAt(0, 0, 0);
  camera.updateProjectionMatrix();

  controls.target.set(0, 0, 0);
  controls.minDistance = dist * 0.1;
  controls.maxDistance = dist * 10;
  controls.update();
}

async function loadGLB(glbBlob) {
  const url = URL.createObjectURL(glbBlob);
  try {
    const loader = new GLTFLoader();
    const gltf = await loader.loadAsync(url);
    return gltf.scene;
  } finally {
    URL.revokeObjectURL(url);
  }
}

/**
 * showModel(canvasEl, glbBlob) -> Promise<void>
 * Render the GLB Blob into canvasEl. Safe to call repeatedly: a prior viewer is
 * torn down first.
 */
export async function showModel(canvasEl, glbBlob) {
  disposeViewer();

  const renderer = new THREE.WebGLRenderer({ canvas: canvasEl, antialias: true });
  renderer.setPixelRatio(Math.min(window.devicePixelRatio, 2));
  renderer.outputColorSpace = THREE.SRGBColorSpace;
  renderer.toneMapping = THREE.ACESFilmicToneMapping;
  renderer.toneMappingExposure = 1.0;
  renderer.shadowMap.enabled = true;
  renderer.shadowMap.type = THREE.PCFSoftShadowMap;

  const scene = new THREE.Scene();
  scene.background = new THREE.Color(0x14171c);

  const pmrem = new THREE.PMREMGenerator(renderer);
  const envRT = pmrem.fromScene(new RoomEnvironment(), 0.04);
  scene.environment = envRT.texture;

  const camera = new THREE.PerspectiveCamera(45, 1, 0.1, 1000);

  const controls = new OrbitControls(camera, canvasEl);
  controls.enableDamping = true;
  controls.dampingFactor = 0.08;
  controls.enablePan = true;
  controls.enableZoom = true;
  controls.autoRotate = true;       // 展示台式自動旋轉，拖曳時可手動轉
  controls.autoRotateSpeed = 2.0;

  const hemi = new THREE.HemisphereLight(0xffffff, 0x404040, 0.6);
  scene.add(hemi);

  const key = new THREE.DirectionalLight(0xffffff, 2.2);
  key.position.set(5, 8, 6);
  key.castShadow = true;
  key.shadow.mapSize.set(2048, 2048);
  scene.add(key);

  const fill = new THREE.DirectionalLight(0xbfd4ff, 0.8);
  fill.position.set(-6, 3, 4);
  scene.add(fill);

  const rim = new THREE.DirectionalLight(0xffffff, 1.0);
  rim.position.set(0, 4, -8);
  scene.add(rim);

  const model = await loadGLB(glbBlob);
  model.traverse((node) => {
    if (node.isMesh) {
      node.castShadow = true;
      node.receiveShadow = true;
    }
  });
  scene.add(model);

  frameModel(model, camera, controls);

  // Ground shadow catcher sits just under the recentered model.
  const groundBox = new THREE.Box3().setFromObject(model);
  const ground = new THREE.Mesh(
    new THREE.PlaneGeometry(1000, 1000),
    new THREE.ShadowMaterial({ opacity: 0.25 })
  );
  ground.rotation.x = -Math.PI / 2;
  ground.position.y = groundBox.min.y;
  ground.receiveShadow = true;
  scene.add(ground);

  function resize() {
    const w = canvasEl.clientWidth || canvasEl.width || 1;
    const h = canvasEl.clientHeight || canvasEl.height || 1;
    renderer.setSize(w, h, false);
    camera.aspect = w / h;
    camera.updateProjectionMatrix();
  }
  resize();
  const ro = new ResizeObserver(resize);
  ro.observe(canvasEl);

  let rafId = 0;
  function animate() {
    rafId = requestAnimationFrame(animate);
    controls.update();
    renderer.render(scene, camera);
  }
  animate();

  viewer = {
    renderer, scene, camera, controls, model, ground,
    pmrem, envRT, ro,
    stop: () => cancelAnimationFrame(rafId),
  };
}

/**
 * disposeViewer() -> void
 * Stop the render loop and release GPU resources. Safe to call when no viewer
 * is active.
 */
export function disposeViewer() {
  if (!viewer) return;
  viewer.stop();
  viewer.ro.disconnect();
  viewer.controls.dispose();
  disposeObject(viewer.model);
  viewer.ground.geometry.dispose();
  viewer.ground.material.dispose();
  viewer.envRT.dispose();
  viewer.pmrem.dispose();
  viewer.renderer.dispose();
  viewer = null;
}

function triggerDownload(blob, filename) {
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(url);
}

// Clone the model and, when scaleMm is given, uniformly scale so its longest
// bounding-box edge becomes scaleMm. Exported units are treated as millimeters,
// which is what 3D-print slicers expect.
function prepareExportModel(scaleMm) {
  const clone = viewer.model.clone(true);
  if (typeof scaleMm === 'number' && scaleMm > 0) {
    const box = new THREE.Box3().setFromObject(clone);
    const size = box.getSize(new THREE.Vector3());
    const longest = Math.max(size.x, size.y, size.z) || 1;
    const factor = scaleMm / longest;
    clone.scale.multiplyScalar(factor);
    clone.updateMatrixWorld(true);
  }
  return clone;
}

/**
 * exportModel(format, scaleMm?) -> Promise<void>
 * format: 'glb' | 'obj' | 'stl'. scaleMm (optional): desired real-world size of
 * the longest bounding-box edge in millimeters. Triggers a browser download.
 */
export async function exportModel(format, scaleMm) {
  if (!viewer) throw new Error('尚未載入模型');

  const model = prepareExportModel(scaleMm);
  const ts = new Date().toISOString().replace(/[:.]/g, '-');

  if (format === 'glb') {
    const exporter = new GLTFExporter();
    const arrayBuffer = await exporter.parseAsync(model, { binary: true });
    triggerDownload(new Blob([arrayBuffer], { type: 'model/gltf-binary' }), `scan-${ts}.glb`);
  } else if (format === 'obj') {
    const text = new OBJExporter().parse(model);
    triggerDownload(new Blob([text], { type: 'text/plain' }), `scan-${ts}.obj`);
  } else if (format === 'stl') {
    const dataView = new STLExporter().parse(model, { binary: true });
    triggerDownload(new Blob([dataView], { type: 'application/octet-stream' }), `scan-${ts}.stl`);
  } else {
    throw new Error(`不支援的格式：${format}`);
  }
}

/**
 * renderShareQR(el, uuid) -> Promise<void>
 * Render a QR code into DOM element el encoding the LAN-shareable viewer URL.
 * Falls back to selectable URL text if QR generation fails.
 */
export async function renderShareQR(el, uuid) {
  const shareUrl = `${location.origin}/view?id=${uuid}`;
  el.replaceChildren();
  try {
    const QRCode = (await import(QR_CDN_URL)).default;
    const canvas = document.createElement('canvas');
    await QRCode.toCanvas(canvas, shareUrl, { width: 220, margin: 1 });
    el.appendChild(canvas);
  } catch {
    const fallback = document.createElement('div');
    fallback.textContent = shareUrl;
    fallback.style.userSelect = 'text';
    fallback.style.wordBreak = 'break-all';
    el.appendChild(fallback);
  }
}
