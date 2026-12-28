import { useEffect, useRef, useState } from "react";
import { AnimatePresence, motion, useReducedMotion } from "motion/react";
import { RotateCcw } from "lucide-react";
import * as THREE from "three";
import { regions, viewBox } from "../assets/indiaPaths.js";

const VB_PARTS = viewBox.split(/\s+/).map(Number);
const VB_W = VB_PARTS[2] || 611.86;
const VB_H = VB_PARTS[3] || 695.7;
const CX = VB_W * 0.5;
const CY = VB_H * 0.5;
const MAP_SCALE = 0.0235;
const MAP_Z_OFFSET = 0.04;
const DEFAULT_MAP_X_OFFSET = -6.8;

// Flush machined architectural slab height across mainland states (zero jagged border crevices).
// Micro-islands use proportionally lower heights so they read as crisp low-lying atolls.
const MAINLAND_RELIEF_DEPTH = 0.56;
const STATE_RELIEF_DEPTH = {
  "IN-LD": 0.14,
  "IN-AN": 0.24,
  "IN-DD": 0.36,
  "IN-PY": 0.42,
};

// Invisible raycast padding for real tiny island/micro-UTs only.
// Pick logic prioritizes micro enclave pads (IN-DD / IN-DN) inside their compact
// footprint so they are easy to click without shadowing Gujarat or Maharashtra.
const MICRO_HIT_PADDING = {
  "IN-LD": 0.48,
  "IN-CH": 0.22,
  "IN-DD": 0.24,
  "IN-DN": 0.26,
  "IN-PY": 0.2,
};

const MICRO_PRIORITY_IDS = new Set(["IN-DD", "IN-DN"]);

function regionLiftHeight(id) {
  return id === "IN-LD" ? 0.34 : id === "IN-AN" ? 0.52 : 1.24;
}

function signedArea(pts) {
  let a = 0;
  for (let i = 0; i < pts.length; i++) {
    const p = pts[i];
    const q = pts[(i + 1) % pts.length];
    a += p[0] * q[1] - q[0] * p[1];
  }
  return a * 0.5;
}

/**
 * Parse straight-line SVG path data (M, m, L, l, Z, z) from indiaPaths.js
 * into cleaned CCW polygon arrays in local map coordinates.
 * Preserves strictly Indian territory (all 36 states/UTs incl. Lakshadweep & A&N).
 */
function parseRegionPolygons(d) {
  const tokens = d.match(/[MLZmlz]|[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?/g);
  if (!tokens) return [];

  const polygons = [];
  const candidates = [];
  let cmd = "";
  let cx = 0;
  let cy = 0;
  let sx = 0;
  let sy = 0;
  let current = [];

  const flush = () => {
    if (current.length >= 3) {
      const first = current[0];
      const last = current[current.length - 1];
      if (Math.hypot(first[0] - last[0], first[1] - last[1]) < 1e-5) {
        current.pop();
      }
      if (current.length >= 3) {
        const area = Math.abs(signedArea(current));
        if (area > 1e-7) {
          if (signedArea(current) < 0) current.reverse();
          polygons.push(current);
        } else {
          candidates.push({ pts: current, area });
        }
      }
    }
    current = [];
  };

  let i = 0;
  while (i < tokens.length) {
    const t = tokens[i];
    if (/^[MLZmlz]$/.test(t)) {
      cmd = t;
      i++;
      if (cmd === "z" || cmd === "Z") {
        cx = sx;
        cy = sy;
        flush();
      }
      continue;
    }
    const xRaw = parseFloat(tokens[i++]);
    const yRaw = parseFloat(tokens[i++]);
    if (Number.isNaN(xRaw) || Number.isNaN(yRaw)) continue;

    if (cmd === "m" || cmd === "M") {
      if (current.length) flush();
      if (cmd === "m") {
        cx += xRaw;
        cy += yRaw;
        cmd = "l";
      } else {
        cx = xRaw;
        cy = yRaw;
        cmd = "L";
      }
      sx = cx;
      sy = cy;
    } else if (cmd === "l") {
      cx += xRaw;
      cy += yRaw;
    } else if (cmd === "L") {
      cx = xRaw;
      cy = yRaw;
    }

    const lx = (cx - CX) * MAP_SCALE;
    const ly = -(cy - CY) * MAP_SCALE;
    const prev = current[current.length - 1];
    if (!prev || Math.hypot(lx - prev[0], ly - prev[1]) > 0.00025) {
      current.push([lx, ly]);
    }
  }
  if (current.length) flush();

  if (!polygons.length && candidates.length) {
    candidates.sort((a, b) => b.area - a.area);
    const best = candidates[0].pts;
    if (signedArea(best) < 0) best.reverse();
    polygons.push(best);
  }
  return polygons;
}

/**
 * Pure in-memory fine ceramic/limestone grain bump map (CSP-safe, zero external requests).
 */
function buildLimestoneBumpTexture() {
  const size = 256;
  const canvas = document.createElement("canvas");
  canvas.width = size;
  canvas.height = size;
  const ctx = canvas.getContext("2d");
  const img = ctx.createImageData(size, size);
  const d = img.data;

  const hash = (x, y) => {
    const s = Math.sin(x * 127.1 + y * 311.7) * 43758.5453123;
    return s - Math.floor(s);
  };
  const vnoise = (u, v, p) => {
    const x = u * p;
    const y = v * p;
    const ix = Math.floor(x);
    const iy = Math.floor(y);
    const fx = x - ix;
    const fy = y - iy;
    const sx = fx * fx * (3 - 2 * fx);
    const sy = fy * fy * (3 - 2 * fy);
    const a = hash(ix % p, iy % p);
    const b = hash((ix + 1) % p, iy % p);
    const c = hash(ix % p, (iy + 1) % p);
    const e = hash((ix + 1) % p, (iy + 1) % p);
    return a + (b - a) * sx + (c - a) * sy + (a - b - c + e) * sx * sy;
  };

  for (let y = 0; y < size; y++) {
    const v = y / size;
    for (let x = 0; x < size; x++) {
      const u = x / size;
      const n =
        vnoise(u, v, 8) * 0.46 +
        vnoise(u, v, 20) * 0.30 +
        vnoise(u, v, 48) * 0.16 +
        vnoise(u, v, 96) * 0.08;
      const val = Math.round(Math.min(255, Math.max(0, n * 255)));
      const idx = (y * size + x) * 4;
      d[idx] = val;
      d[idx + 1] = val;
      d[idx + 2] = val;
      d[idx + 3] = 255;
    }
  }
  ctx.putImageData(img, 0, 0);

  const tex = new THREE.CanvasTexture(canvas);
  tex.wrapS = THREE.RepeatWrapping;
  tex.wrapT = THREE.RepeatWrapping;
  tex.minFilter = THREE.LinearMipmapLinearFilter;
  tex.magFilter = THREE.LinearFilter;
  tex.generateMipmaps = true;
  tex.needsUpdate = true;
  return tex;
}

// Micro-UTs that receive an architectural surveyor locator ring when hovered/selected
// so tiny archipelagos and enclaves (like Lakshadweep) read unmistakably on selection.
const MICRO_LOCATOR_RADIUS = {
  "IN-LD": 1.15,
  "IN-CH": 0.62,
  "IN-DD": 1.05,
  "IN-DN": 0.92,
  "IN-PY": 0.78,
  "IN-DL": 0.68,
};

// Optional offset shifts a micro-UT ring slightly off tight inland seams so it reads clearly
const MICRO_LOCATOR_OFFSET = {
  "IN-DN": { x: -0.48, y: -0.04 },
};

const MICRO_HIT_OFFSET = {
  "IN-DN": { x: -0.34, y: -0.04 },
};

/**
 * Clean matte LIGHT architectural atlas backdrop plate (Civic Cobalt palette):
 * - Focused gallery spotlight lifting the 3D India relief on the left
 * - Slightly quieter cool slate-mist tone on the right text side
 * - Crisp navy-slate cartographic hairlines & quiet `+` registration ticks
 * - Zero heavy loops, near-zero GPU cost
 */
function buildAtlasPlate() {
  const geom = new THREE.PlaneGeometry(140, 110, 1, 1);
  geom.rotateX(-Math.PI / 2);

  const mat = new THREE.ShaderMaterial({
    toneMapped: false,
    uniforms: {
      uMapCenter: { value: new THREE.Vector2(DEFAULT_MAP_X_OFFSET, MAP_Z_OFFSET) },
      uBaseColor: { value: new THREE.Color("#E2EAF2") },
      uSpotColor: { value: new THREE.Color("#FFFFFF") },
      uRightColor: { value: new THREE.Color("#D4DFEC") },
      uEdgeColor: { value: new THREE.Color("#CEDAE8") },
      uGridColor: { value: new THREE.Color("#334155") },
    },
    vertexShader: /* glsl */ `
      varying vec3 vWorldPos;
      void main() {
        vec4 world = modelMatrix * vec4(position, 1.0);
        vWorldPos = world.xyz;
        gl_Position = projectionMatrix * viewMatrix * world;
      }
    `,
    fragmentShader: /* glsl */ `
      uniform vec2 uMapCenter;
      uniform vec3 uBaseColor;
      uniform vec3 uSpotColor;
      uniform vec3 uRightColor;
      uniform vec3 uEdgeColor;
      uniform vec3 uGridColor;
      varying vec3 vWorldPos;

      void main() {
        vec2 p = vWorldPos.xz;

        // Distinct studio spotlight pool centered behind the left 3D India relief map
        vec2 dSpot = (p - (uMapCenter + vec2(-0.5, -0.6))) / vec2(10.8, 12.6);
        float spotCore = exp(-dot(dSpot, dSpot) * 1.15);
        float spotHalo = exp(-dot(dSpot, dSpot) * 0.42);

        // Gentle outer falloff away from the map
        vec2 dV = p / vec2(28.0, 21.0);
        float vig = smoothstep(0.45, 1.45, length(dV));

        vec3 col = mix(uBaseColor, uEdgeColor, vig * 0.55);

        // Noticeable cooler, quieter slate-mist past the center toward the right text column
        float rightQuiet = smoothstep(uMapCenter.x + 5.0, uMapCenter.x + 17.5, p.x);
        col = mix(col, uRightColor, rightQuiet * 0.72);

        // Bright #FFFFFF / #F8FAFC studio pool around India (true sRGB, toneMapped: false)
        col = mix(col, uSpotColor, clamp(spotHalo * 0.48 + spotCore * 0.62, 0.0, 1.0));

        // Anti-aliased drafting grid hairlines + delicate crosshair ticks
        vec2 cell = p * 0.28;
        vec2 grid = abs(fract(cell - 0.5) - 0.5) / max(fwidth(cell), vec2(0.002));
        float line = 1.0 - min(min(grid.x, grid.y), 1.0);
        float lineMask = smoothstep(0.15, 0.95, line);

        vec2 fracCell = abs(fract(cell + 0.5) - 0.5);
        float distX = fracCell.x / max(fwidth(cell.x), 0.002);
        float distY = fracCell.y / max(fwidth(cell.y), 0.002);
        float tickX = (1.0 - smoothstep(0.2, 1.1, distY)) * (1.0 - smoothstep(3.5, 5.5, distX));
        float tickY = (1.0 - smoothstep(0.2, 1.1, distX)) * (1.0 - smoothstep(3.5, 5.5, distY));
        float ticks = max(tickX, tickY);

        float gridFade = (1.0 - smoothstep(0.65, 1.65, length(dV))) * mix(1.0, 0.4, rightQuiet);
        col = mix(col, uGridColor, lineMask * 0.068 * gridFade + ticks * 0.13 * gridFade);

        // Smooth bottom transition into exact #F8FAFC canvas below
        float bottomBlend = smoothstep(6.0, 11.6, p.y);
        col = mix(col, vec3(0.9725, 0.9804, 0.9882), bottomBlend * 0.85);

        gl_FragColor = vec4(col, 1.0);
        #include <colorspace_fragment>
      }
    `,
    side: THREE.FrontSide,
    depthWrite: true,
  });

  const mesh = new THREE.Mesh(geom, mat);
  mesh.position.y = -0.02;
  mesh.receiveShadow = false;
  return { mesh, geom, mat };
}

/**
 * Clean static SVG fallback if WebGL is unavailable or context is lost.
 */
function StaticIndiaFallback({ selected, hovered, onSelect, onHover }) {
  return (
    <div className="hero-3d-fallback" role="region" aria-label="India relief map fallback">
      <svg
        viewBox={viewBox}
        className="hero-3d-fallback-svg"
        role="group"
        aria-label="States and union territories of India"
      >
        {regions.map((region) => {
          const isSel = selected?.id === region.id;
          const isHov = hovered?.id === region.id;
          return (
            <path
              key={region.id}
              d={region.d}
              tabIndex={0}
              role="button"
              aria-label={region.name}
              aria-pressed={isSel}
              className={`fallback-region${isSel ? " is-selected" : ""}${isHov ? " is-hovered" : ""}`}
              onPointerEnter={() => onHover(region)}
              onPointerLeave={() => onHover(null)}
              onFocus={() => onHover(region)}
              onBlur={() => onHover(null)}
              onClick={() => onSelect(isSel ? null : region)}
              onKeyDown={(e) => {
                if (e.key === "Enter" || e.key === " ") {
                  e.preventDefault();
                  onSelect(isSel ? null : region);
                }
              }}
            />
          );
        })}
      </svg>
    </div>
  );
}

export default function HeroScene3D() {
  const containerRef = useRef(null);
  const selectedIdRef = useRef(null);
  const hoveredIdRef = useRef(null);
  const requestRenderRef = useRef(null);
  const reducedMotion = useReducedMotion();
  const reducedRef = useRef(Boolean(reducedMotion));

  const [selected, setSelected] = useState(null);
  const [hovered, setHovered] = useState(null);
  const [webglFailed, setWebglFailed] = useState(false);

  useEffect(() => {
    reducedRef.current = Boolean(reducedMotion);
    requestRenderRef.current?.();
  }, [reducedMotion]);

  useEffect(() => {
    selectedIdRef.current = selected?.id || null;
    requestRenderRef.current?.();
  }, [selected]);

  useEffect(() => {
    hoveredIdRef.current = hovered?.id || null;
    requestRenderRef.current?.();
  }, [hovered]);

  useEffect(() => {
    const host = containerRef.current;
    if (!host) return;

    let renderer;
    try {
      renderer = new THREE.WebGLRenderer({
        antialias: true,
        powerPreference: "high-performance",
        alpha: false,
      });
    } catch {
      setWebglFailed(true);
      return;
    }

    const canvas = renderer.domElement;
    canvas.className = "hero-3d-canvas";
    canvas.setAttribute("aria-hidden", "true");
    renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
    renderer.shadowMap.enabled = true;
    renderer.shadowMap.type = THREE.PCFShadowMap;
    renderer.toneMapping = THREE.ACESFilmicToneMapping;
    renderer.toneMappingExposure = 1.04;
    renderer.outputColorSpace = THREE.SRGBColorSpace;
    host.appendChild(canvas);

    const scene = new THREE.Scene();
    scene.background = new THREE.Color("#E8EEF5");

    const initW = host.clientWidth || 1440;
    const initH = host.clientHeight || 820;
    const camera = new THREE.PerspectiveCamera(34, initW / initH, 0.5, 160);
    const baseCamPos = new THREE.Vector3(0.0, 27.6, 13.8);
    const baseLookAt = new THREE.Vector3(0.0, 0.0, 0.25);
    camera.position.copy(baseCamPos);
    camera.lookAt(baseLookAt);
    renderer.setSize(initW, initH, false);

    // Bright daylight gallery raking light: crisp warm key + cool soft fill + subtle rim
    const sunOffset = new THREE.Vector3(-22, 16, 12);
    const sunTarget = new THREE.Object3D();
    sunTarget.position.set(DEFAULT_MAP_X_OFFSET, 0, MAP_Z_OFFSET);
    scene.add(sunTarget);

    const sunLight = new THREE.DirectionalLight("#FFFFFF", 1.72);
    sunLight.position.copy(sunTarget.position).add(sunOffset);
    sunLight.target = sunTarget;
    sunLight.castShadow = true;
    sunLight.shadow.mapSize.set(2048, 2048);
    sunLight.shadow.camera.near = 4;
    sunLight.shadow.camera.far = 68;
    sunLight.shadow.camera.left = -14;
    sunLight.shadow.camera.right = 14;
    sunLight.shadow.camera.top = 14;
    sunLight.shadow.camera.bottom = -14;
    sunLight.shadow.bias = -0.00035;
    sunLight.shadow.normalBias = 0.025;
    sunLight.shadow.radius = 3.0;
    scene.add(sunLight);

    // Soft sky-bounce daylight so extruded limestone stays airy yet sculpted
    const hemiLight = new THREE.HemisphereLight("#F8FAFC", "#94A3B8", 0.96);
    scene.add(hemiLight);

    // Delicate cool rim lifting the eastern relief wall against drafting mist
    const rimLight = new THREE.DirectionalLight("#DBEAFE", 0.44);
    rimLight.position.set(20, 10, -16);
    scene.add(rimLight);

    const disposables = [];
    const register = (obj) => {
      disposables.push(obj);
      return obj;
    };

    // Daylight drafting plate + soft cool slate-blue cast shadow layer
    const plate = buildAtlasPlate();
    scene.add(plate.mesh);
    register(plate.geom);
    register(plate.mat);

    const shadowGeom = register(new THREE.PlaneGeometry(140, 110));
    shadowGeom.rotateX(-Math.PI / 2);
    const shadowMat = register(
      new THREE.ShadowMaterial({
        color: "#0F172A",
        opacity: 0.2,
      })
    );
    const shadowFloor = new THREE.Mesh(shadowGeom, shadowMat);
    shadowFloor.position.y = -0.01;
    shadowFloor.receiveShadow = true;
    scene.add(shadowFloor);

    const stoneBump = register(buildLimestoneBumpTexture());
    const parsedRegions = regions.map((region) => ({
      region,
      polygons: parseRegionPolygons(region.d),
    }));

    const mapGroup = new THREE.Group();
    mapGroup.rotation.x = -Math.PI / 2;
    mapGroup.position.set(DEFAULT_MAP_X_OFFSET, 0.0, MAP_Z_OFFSET);
    scene.add(mapGroup);

    // Civic Cobalt 60-30-10 materials: crisp alabaster plaster, cobalt-ice hover, cobalt select
    const colorBase = new THREE.Color("#FFFFFF");
    const colorHover = new THREE.Color("#DBEAFE");
    const colorSelected = new THREE.Color("#2563EB");
    const colorDim = new THREE.Color("#E2E8F0");
    const emissiveOff = new THREE.Color("#000000");
    const emissiveHover = new THREE.Color("#1E3A8A");
    const emissiveSel = new THREE.Color("#172554");
    const borderBase = new THREE.Color("#475569");
    const borderHover = new THREE.Color("#0F172A");
    const borderSel = new THREE.Color("#1E3A8A");

    // Architectural surveyor locator ring for micro-UTs (Lakshadweep, DNH, DD, etc.)
    const locatorGroup = new THREE.Group();
    locatorGroup.position.set(0, 0, 0.025);
    const locatorInnerGeom = register(new THREE.RingGeometry(0.84, 0.90, 48));
    const locatorInnerMat = register(
      new THREE.MeshBasicMaterial({
        color: new THREE.Color("#2563EB"),
        transparent: true,
        opacity: 0,
        depthWrite: false,
        depthTest: false,
        side: THREE.DoubleSide,
      })
    );
    const locatorFillGeom = register(new THREE.CircleGeometry(0.84, 48));
    const locatorFillMat = register(
      new THREE.MeshBasicMaterial({
        color: new THREE.Color("#2563EB"),
        transparent: true,
        opacity: 0,
        depthWrite: false,
        depthTest: false,
        side: THREE.DoubleSide,
      })
    );
    const locatorInner = new THREE.Mesh(locatorInnerGeom, locatorInnerMat);
    const locatorFill = new THREE.Mesh(locatorFillGeom, locatorFillMat);
    // Set renderOrder on the Mesh objects directly (Three.js does not inherit Group.renderOrder)
    locatorFill.renderOrder = 19;
    locatorInner.renderOrder = 20;
    locatorInner.raycast = () => {};
    locatorFill.raycast = () => {};
    locatorGroup.add(locatorFill);
    locatorGroup.add(locatorInner);
    locatorGroup.visible = false;
    mapGroup.add(locatorGroup);
    const locatorCenters = {};
    let locatorMix = 0;
    let locatorScale = 1;
    let activeLocatorId = null;

    const hitMat = register(
      new THREE.MeshBasicMaterial({
        transparent: true,
        opacity: 0,
        depthWrite: false,
      })
    );

    const stateEntries = [];
    const pickableMeshes = [];

    parsedRegions.forEach(({ region, polygons }, idx) => {
      if (!polygons.length) return;

      const shapes = polygons.map((poly) => {
        const shape = new THREE.Shape();
        shape.moveTo(poly[0][0], poly[0][1]);
        for (let i = 1; i < poly.length; i++) {
          shape.lineTo(poly[i][0], poly[i][1]);
        }
        shape.closePath();
        return shape;
      });

      const depth = STATE_RELIEF_DEPTH[region.id] || MAINLAND_RELIEF_DEPTH;
      const isMicroIsland = region.id === "IN-LD" || region.id === "IN-AN";
      const bevelT = isMicroIsland ? 0.018 : 0.032;
      const geom = register(
        new THREE.ExtrudeGeometry(shapes, {
          depth,
          bevelEnabled: true,
          bevelThickness: bevelT,
          bevelSize: isMicroIsland ? 0.01 : 0.014,
          bevelSegments: 2,
          curveSegments: 1,
        })
      );
      geom.computeBoundingBox();
      geom.computeBoundingSphere();

      // Subtle ceramic-tile tonal stepping so neighboring states separate naturally
      const shadeJitter = ((idx * 37) % 9) / 100 - 0.04;
      const tileColor = colorBase.clone().offsetHSL(0, 0, shadeJitter * 0.48);

      const mat = register(
        new THREE.MeshStandardMaterial({
          color: tileColor.clone(),
          roughness: 0.72,
          metalness: 0.04,
          bumpMap: stoneBump,
          bumpScale: 0.016,
          emissive: emissiveOff.clone(),
          emissiveIntensity: 0,
        })
      );

      const group = new THREE.Group();
      const mesh = new THREE.Mesh(geom, mat);
      mesh.castShadow = true;
      mesh.receiveShadow = true;
      mesh.userData = { region, isHitPad: false };
      group.add(mesh);
      pickableMeshes.push(mesh);

      const pad = MICRO_HIT_PADDING[region.id];
      if (pad && geom.boundingBox) {
        const box = geom.boundingBox;
        const hOff = MICRO_HIT_OFFSET[region.id] || { x: 0, y: 0 };
        const sx = Math.max(box.max.x - box.min.x, 0.05) + pad * 2 + Math.abs(hOff.x);
        const sy = Math.max(box.max.y - box.min.y, 0.05) + pad * 2;
        const hitGeom = register(new THREE.BoxGeometry(sx, sy, depth + 0.18));
        const hitMesh = new THREE.Mesh(hitGeom, hitMat);
        hitMesh.position.set(
          (box.min.x + box.max.x) * 0.5 + hOff.x,
          (box.min.y + box.max.y) * 0.5 + hOff.y,
          depth * 0.5
        );
        hitMesh.userData = { region, isHitPad: true };
        group.add(hitMesh);
        pickableMeshes.push(hitMesh);
      }

      // Quiet, refined engraved hairline borders (calm even in dense Northeast states)
      const borderMat = register(
        new THREE.LineBasicMaterial({
          color: borderBase.clone(),
          transparent: true,
          opacity: 0.34,
        })
      );
      const topZ = depth + bevelT + 0.008;
      for (const poly of polygons) {
        const pts = poly.map(([x, y]) => new THREE.Vector3(x, y, topZ));
        const lineGeom = register(new THREE.BufferGeometry().setFromPoints(pts));
        const line = new THREE.LineLoop(lineGeom, borderMat);
        line.raycast = () => {};
        group.add(line);
      }

      // Store bounding-box centroid (+ optional clear offset) for micro-UT locator ring placement
      if (MICRO_LOCATOR_RADIUS[region.id] && geom.boundingBox) {
        const box = geom.boundingBox;
        const lOff = MICRO_LOCATOR_OFFSET[region.id] || { x: 0, y: 0 };
        locatorCenters[region.id] = {
          x: (box.min.x + box.max.x) * 0.5 + lOff.x,
          y: (box.min.y + box.max.y) * 0.5 + lOff.y,
          radius: MICRO_LOCATOR_RADIUS[region.id],
        };
      }

      mapGroup.add(group);
      stateEntries.push({
        region,
        group,
        mat,
        borderMat,
        tileColor,
        z: 0,
        vz: 0,
        mixSel: 0,
        mixHov: 0,
        mixDim: 0,
      });
    });

    const tmpColor = new THREE.Color();
    const tmpEmissive = new THREE.Color();
    const tmpBorder = new THREE.Color();

    const raycaster = new THREE.Raycaster();
    const pointerNdc = new THREE.Vector2(-10, -10);
    let pointerInside = false;

    const updatePointer = (clientX, clientY) => {
      const rect = canvas.getBoundingClientRect();
      if (!rect.width || !rect.height) return;
      const nx = ((clientX - rect.left) / rect.width) * 2 - 1;
      const ny = -((clientY - rect.top) / rect.height) * 2 + 1;
      pointerNdc.set(nx, ny);
      pointerInside = nx >= -1 && nx <= 1 && ny >= -1 && ny <= 1;
    };

    const pickRegion = () => {
      if (!pointerInside) return null;
      raycaster.setFromCamera(pointerNdc, camera);
      const hits = raycaster.intersectObjects(pickableMeshes, false);
      if (!hits.length) return null;
      const microReal = hits.find(
        (h) => !h.object.userData.isHitPad && MICRO_PRIORITY_IDS.has(h.object.userData.region.id)
      );
      if (microReal) return microReal.object.userData.region;
      const microPad = hits.find(
        (h) => h.object.userData.isHitPad && MICRO_PRIORITY_IDS.has(h.object.userData.region.id)
      );
      if (microPad) return microPad.object.userData.region;
      const realHit = hits.find((h) => !h.object.userData.isHitPad);
      return (realHit || hits[0]).object.userData.region;
    };

    const onPointerMove = (e) => {
      updatePointer(e.clientX, e.clientY);
      const hit = pickRegion();
      const nextId = hit?.id || null;
      if (nextId !== hoveredIdRef.current) {
        hoveredIdRef.current = nextId;
        setHovered(hit);
        canvas.style.cursor = hit ? "pointer" : "default";
        requestRenderRef.current?.();
      }
    };

    const onPointerLeave = () => {
      pointerInside = false;
      if (hoveredIdRef.current !== null) {
        hoveredIdRef.current = null;
        setHovered(null);
        canvas.style.cursor = "default";
        requestRenderRef.current?.();
      }
    };

    const onClick = (e) => {
      updatePointer(e.clientX, e.clientY);
      const hit = pickRegion();
      if (!hit) {
        if (selectedIdRef.current !== null) {
          selectedIdRef.current = null;
          setSelected(null);
          requestRenderRef.current?.();
        }
        return;
      }
      const next = selectedIdRef.current === hit.id ? null : hit;
      selectedIdRef.current = next?.id || null;
      setSelected(next);
      requestRenderRef.current?.();
    };

    const onContextLost = (e) => {
      e.preventDefault();
      if (rafId !== null) {
        window.cancelAnimationFrame(rafId);
        rafId = null;
      }
      setWebglFailed(true);
    };

    const onContextRestored = () => {
      setWebglFailed(false);
      requestRenderRef.current?.();
    };

    canvas.addEventListener("pointermove", onPointerMove);
    canvas.addEventListener("pointerleave", onPointerLeave);
    canvas.addEventListener("click", onClick);
    canvas.addEventListener("webglcontextlost", onContextLost, false);
    canvas.addEventListener("webglcontextrestored", onContextRestored, false);

    let inView = true;
    const io = new IntersectionObserver(
      ([entry]) => {
        inView = entry.isIntersecting;
        if (inView) requestRenderRef.current?.();
      },
      { threshold: 0.05 }
    );
    io.observe(host);

    const resize = () => {
      const w = host.clientWidth || 1440;
      const h = host.clientHeight || 820;
      renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
      camera.aspect = w / h;

      const isNarrow = w < 960;
      const aspectBoost = Math.max(0, 1.5 - camera.aspect) * 10.0;
      baseCamPos.set(
        0.0,
        (isNarrow ? 32.0 : 27.6) + aspectBoost * (isNarrow ? 1.45 : 0.84),
        (isNarrow ? 12.0 : 13.8) + aspectBoost * (isNarrow ? 0.42 : 0.32)
      );
      baseLookAt.set(0.0, 0.0, isNarrow ? 0.8 : 0.25);
      camera.position.copy(baseCamPos);
      camera.lookAt(baseLookAt);

      const leftOffset = (() => {
        if (isNarrow) return 0.0;
        const dist = baseCamPos.distanceTo(baseLookAt);
        const halfW = dist * Math.tan(THREE.MathUtils.degToRad(camera.fov * 0.5)) * camera.aspect;
        const mapHalfW = VB_W * 0.5 * MAP_SCALE;
        const targetLeft = THREE.MathUtils.lerp(
          0.048,
          0.095,
          THREE.MathUtils.clamp((camera.aspect - 1.5) / 0.7, 0, 1)
        );
        return THREE.MathUtils.clamp((-1 + 2 * targetLeft) * halfW + mapHalfW, -10.2, -2.4);
      })();

      mapGroup.position.x = leftOffset;
      mapGroup.position.z = isNarrow ? 1.0 : MAP_Z_OFFSET;
      plate.mat.uniforms.uMapCenter.value.set(mapGroup.position.x, mapGroup.position.z);

      // Keep the 2048x2048 shadow map tightly centered on India at every aspect ratio
      sunTarget.position.set(mapGroup.position.x, 0, mapGroup.position.z);
      sunLight.position.copy(sunTarget.position).add(sunOffset);
      sunTarget.updateMatrixWorld();

      camera.updateProjectionMatrix();
      renderer.setSize(w, h, false);
      requestRenderRef.current?.();
    };
    const ro = new ResizeObserver(resize);
    ro.observe(host);
    resize();

    // On-demand render loop: sleeps at 0% GPU when all state springs have settled
    let rafId = null;
    let lastTime = performance.now();
    let disposed = false;

    const stepAndRender = (now) => {
      if (disposed) return;
      rafId = null;
      const dt = Math.min(0.05, Math.max(0.001, (now - lastTime) / 1000));
      lastTime = now;

      const isReduced = reducedRef.current;
      const selId = selectedIdRef.current;
      const hovId = hoveredIdRef.current;
      const hasSelection = selId !== null;
      const colorEase = isReduced ? 1 : 1 - Math.exp(-dt * 12.0);
      let stillAnimating = false;

      for (let i = 0; i < stateEntries.length; i++) {
        const s = stateEntries[i];
        const isSel = s.region.id === selId;
        const isHov = s.region.id === hovId;
        const targetZ = isSel
          ? regionLiftHeight(s.region.id)
          : isHov
            ? 0.24
            : 0;

        if (isReduced) {
          s.z = targetZ;
          s.vz = 0;
        } else {
          const stiffness = isSel ? 180 : 220;
          const damping = isSel ? 18 : 23;
          const force = (targetZ - s.z) * stiffness - s.vz * damping;
          s.vz += force * dt;
          s.z += s.vz * dt;
          if (Math.abs(targetZ - s.z) < 0.0008 && Math.abs(s.vz) < 0.0008) {
            s.z = targetZ;
            s.vz = 0;
          } else {
            stillAnimating = true;
          }
        }
        s.group.position.z = s.z;

        const tSel = isSel ? 1 : 0;
        const tHov = !isSel && isHov ? 1 : 0;
        const tDim = hasSelection && !isSel && !isHov ? 1 : 0;

        s.mixSel += (tSel - s.mixSel) * colorEase;
        s.mixHov += (tHov - s.mixHov) * colorEase;
        s.mixDim += (tDim - s.mixDim) * colorEase;
        if (
          Math.abs(tSel - s.mixSel) > 0.002 ||
          Math.abs(tHov - s.mixHov) > 0.002 ||
          Math.abs(tDim - s.mixDim) > 0.002
        ) {
          stillAnimating = true;
        } else {
          s.mixSel = tSel;
          s.mixHov = tHov;
          s.mixDim = tDim;
        }

        tmpColor.copy(s.tileColor);
        tmpColor.lerp(colorDim, s.mixDim * 0.25);
        tmpColor.lerp(colorHover, s.mixHov * 0.62);
        tmpColor.lerp(colorSelected, s.mixSel);
        s.mat.color.copy(tmpColor);
        s.mat.roughness = 0.78 - s.mixSel * 0.14 - s.mixHov * 0.08;

        tmpEmissive.copy(emissiveOff);
        tmpEmissive.lerp(emissiveHover, s.mixHov);
        tmpEmissive.lerp(emissiveSel, s.mixSel);
        s.mat.emissive.copy(tmpEmissive);
        s.mat.emissiveIntensity = s.mixSel * 0.12 + s.mixHov * 0.06;

        tmpBorder.copy(borderBase);
        tmpBorder.lerp(borderHover, s.mixHov);
        tmpBorder.lerp(borderSel, s.mixSel);
        s.borderMat.color.copy(tmpBorder);
        s.borderMat.opacity = Math.max(
          0.22,
          0.34 - s.mixDim * 0.1 + s.mixHov * 0.52 + s.mixSel * 0.42
        );
      }

      // Smooth architectural surveyor ring for hovered/selected micro-UTs (e.g. Lakshadweep)
      const locCandidate =
        (selId && locatorCenters[selId] && selId) ||
        (hovId && locatorCenters[hovId] && hovId) ||
        null;
      const isLocSelected = Boolean(locCandidate && locCandidate === selId);
      if (locCandidate) {
        activeLocatorId = locCandidate;
        const c = locatorCenters[locCandidate];
        // Float the locator ring above the flush mainland slab for inland/coastal enclaves
        const ringZ = locCandidate === "IN-LD" ? 0.028 : MAINLAND_RELIEF_DEPTH + 0.06;
        locatorGroup.position.set(c.x, c.y, ringZ);
      }
      const targetLocMix = locCandidate ? (isLocSelected ? 1.0 : 0.65) : 0;
      const targetLocScale = activeLocatorId
        ? locatorCenters[activeLocatorId].radius * (isLocSelected ? 1.0 : 1.08)
        : 1.0;
      locatorMix += (targetLocMix - locatorMix) * colorEase;
      locatorScale += (targetLocScale - locatorScale) * colorEase;
      if (Math.abs(targetLocMix - locatorMix) > 0.004 || Math.abs(targetLocScale - locatorScale) > 0.004) {
        stillAnimating = true;
      } else {
        locatorMix = targetLocMix;
        locatorScale = targetLocScale;
      }
      locatorGroup.visible = locatorMix > 0.01;
      if (locatorGroup.visible) {
        locatorGroup.scale.set(locatorScale, locatorScale, 1);
        locatorInnerMat.color.set(isLocSelected ? "#2563EB" : "#0F172A");
        locatorFillMat.color.set(isLocSelected ? "#2563EB" : "#0F172A");
        locatorInnerMat.opacity = locatorMix * (isLocSelected ? 0.92 : 0.55);
        locatorFillMat.opacity = locatorMix * (isLocSelected ? 0.13 : 0.06);
      }

      renderer.render(scene, camera);

      if (stillAnimating && !isReduced && inView && !disposed) {
        rafId = window.requestAnimationFrame(stepAndRender);
      }
    };

    const scheduleRender = () => {
      if (disposed || rafId !== null) return;
      lastTime = performance.now();
      rafId = window.requestAnimationFrame(stepAndRender);
    };
    requestRenderRef.current = scheduleRender;
    scheduleRender();

    return () => {
      disposed = true;
      requestRenderRef.current = null;
      if (rafId !== null) window.cancelAnimationFrame(rafId);
      io.disconnect();
      ro.disconnect();
      canvas.removeEventListener("pointermove", onPointerMove);
      canvas.removeEventListener("pointerleave", onPointerLeave);
      canvas.removeEventListener("click", onClick);
      canvas.removeEventListener("webglcontextlost", onContextLost);
      canvas.removeEventListener("webglcontextrestored", onContextRestored);
      for (const item of disposables) {
        item?.dispose?.();
      }
      renderer.dispose();
      canvas.remove();
    };
  }, []);

  const badgeRegion = selected || hovered;

  return (
    <div className="hero-stage-full" ref={containerRef} aria-label="Interactive 3D architectural relief map of India">
      {webglFailed && (
        <StaticIndiaFallback
          selected={selected}
          hovered={hovered}
          onSelect={setSelected}
          onHover={setHovered}
        />
      )}

      <AnimatePresence mode="wait">
        {badgeRegion && (
          <motion.div
            key={badgeRegion.id}
            className={`stage-state-badge${selected?.id === badgeRegion.id ? " is-selected" : ""}`}
            initial={{ opacity: 0, y: 10, scale: 0.96 }}
            animate={{ opacity: 1, y: 0, scale: 1 }}
            exit={{ opacity: 0, y: 6, scale: 0.97 }}
            transition={{ type: "spring", stiffness: 420, damping: 32 }}
            role="status"
            aria-live="polite"
          >
            <span className="stage-badge-dot" aria-hidden="true" />
            <span className="stage-badge-name">{badgeRegion.name}</span>
            <code className="stage-badge-code">{badgeRegion.id}</code>
            {selected?.id === badgeRegion.id && (
              <button
                type="button"
                className="stage-badge-reset"
                onClick={() => setSelected(null)}
                aria-label="Reset selected state"
              >
                <RotateCcw size={12} aria-hidden="true" />
                Reset
              </button>
            )}
          </motion.div>
        )}
      </AnimatePresence>
    </div>
  );
}
