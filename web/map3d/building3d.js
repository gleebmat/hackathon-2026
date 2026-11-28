// 3D model of AAU buildings (Three.js). API per docs/PLAN.md:
//   const b = createBuilding(containerEl, campusJson)   // campus.json ({buildings:[...]}) or a single building
//   b.setStatus(id, {status, noise_class, live, board}); b.focusRoom(id); b.showAll(); b.setFloor(n|null); b.onRoomClick(cb)
//   extras: b.setBuilding(id|null), b.buildings(), b.setOfficesVisible(bool), b.onRoomHover(cb), b.rooms()
//   Roofs are always see-through.
import * as THREE from "three";
import { OrbitControls } from "three/addons/controls/OrbitControls.js";
import { FontLoader } from "three/addons/loaders/FontLoader.js";
import { TextGeometry } from "three/addons/geometries/TextGeometry.js";

const FONT_URL = "https://cdn.jsdelivr.net/npm/three@0.160.0/examples/fonts/helvetiker_bold.typeface.json";

const TYPE_COLOR = { seminar: 0xc7d3e6, office: 0xe3e7ee, wc: 0xd6dde8, hall: 0xdbe2ec, atrium: 0xd2e0dc, foyer: 0xf1f3f7 };
const STATUS_COLOR = { free: 0xffffff, partial: 0xe2a43c, full: 0xc8412f, ghost: 0x8b5cf6, closed: 0x94a3b8,
  unbookable: 0x8a97ab };   // unbookable (55+ seats): dark and see-through, with a lock badge   // ghost = the site's violet (--ghost)
const HOVER_COLOR = new THREE.Color(0x2f5be0);   // the room under the mouse blends towards this blue
const HIDDEN_BY_DEFAULT = new Set(["office", "wc", "foyer"]);  // "offices" toggle
const SLAB = 0.35;

/**
 * @param el     container element (the canvas fills it)
 * @param input  campus.json ({buildings: [...]}) or a single building
 * @param opts   {controls: true}: draws a small building / floor selector inside the container. Pass
 *               {controls: false} if the page has its own buttons (they should call setBuilding / setFloor);
 *               {onSelect({building, floor})} is called whenever the built-in selector changes (floor null = all).
 */
export function createBuilding(el, input, opts = {}) {
  const entranceLabel = opts.labels?.entrance ?? "Main entrance";
  const pendingEntrances = [];
  const buildings = input.buildings ?? [{ id: input.building, ...input,
    blocks: [{ x: 0, z: 0, w: input.outer.w, d: input.outer.d, courtyard: input.courtyard }] }];

  // --- renderer, scene, camera ---
  const renderer = new THREE.WebGLRenderer({ antialias: true, alpha: true });
  renderer.setPixelRatio(Math.min(devicePixelRatio, 2));
  renderer.shadowMap.enabled = true;
  el.appendChild(renderer.domElement);
  const scene = new THREE.Scene();
  const camera = new THREE.PerspectiveCamera(40, 1, 0.5, 2000);
  const controls = new OrbitControls(camera, renderer.domElement);
  controls.enableDamping = true;
  controls.maxPolarAngle = Math.PI * 0.49;
  controls.minDistance = 6;
  controls.maxDistance = 600;

  scene.add(new THREE.HemisphereLight(0xffffff, 0x9aa6b8, 1.7));
  const sun = new THREE.DirectionalLight(0xffffff, 1.5);
  sun.position.set(-60, 120, 40);
  sun.castShadow = true;
  Object.assign(sun.shadow.camera, { left: -320, right: 320, top: 320, bottom: -320, far: 900 });
  sun.shadow.mapSize.set(4096, 4096);
  scene.add(sun);

  // --- materials ---
  const slabMat = new THREE.MeshStandardMaterial({ color: 0xd5dce6, roughness: 0.9 });
  const roofMat = new THREE.MeshStandardMaterial({ color: 0xd4dee9, roughness: 0.4, transparent: true, opacity: 0.14, depthWrite: false });  // always see-through
  const glass = new THREE.MeshStandardMaterial({ color: 0xeef2f8, transparent: true, opacity: 0.18, depthWrite: false });

  // --- helpers ---
  const rect = (path, x, z, w, d) => {   // shape coords are (x, -z): the extrusion is rotated onto the ground
    path.moveTo(x - w / 2, -(z - d / 2)); path.lineTo(x + w / 2, -(z - d / 2));
    path.lineTo(x + w / 2, -(z + d / 2)); path.lineTo(x - w / 2, -(z + d / 2)); path.closePath();
  };
  // footprint corners of a block: explicit polygon [[x,z],...] or the rectangle x,z,w,d
  const corners = (b) => b.poly ?? [[b.x - b.w / 2, b.z - b.d / 2], [b.x + b.w / 2, b.z - b.d / 2],
                                     [b.x + b.w / 2, b.z + b.d / 2], [b.x - b.w / 2, b.z + b.d / 2]];
  const polyShape = (pts, ox = 0, oz = 0) => {
    const s = new THREE.Shape();
    pts.forEach(([x, z], i) => (i ? s.lineTo(x - ox, -(z - oz)) : s.moveTo(x - ox, -(z - oz))));
    s.closePath();
    return s;
  };
  const inside = ([px, pz], pts) => {   // point in polygon (ray casting)
    let hit = false;
    for (let i = 0, j = pts.length - 1; i < pts.length; j = i++) {
      const [xi, zi] = pts[i], [xj, zj] = pts[j];
      if ((zi > pz) !== (zj > pz) && px < ((xj - xi) * (pz - zi)) / (zj - zi) + xi) hit = !hit;
    }
    return hit;
  };
  const roomCorners = (r) => r.poly ?? [[r.x - r.w / 2, r.z - r.d / 2], [r.x + r.w / 2, r.z - r.d / 2],
                                        [r.x + r.w / 2, r.z + r.d / 2], [r.x - r.w / 2, r.z + r.d / 2]];
  // `openings`: outlines of tall rooms below that pass through this slab (only those inside this block are cut)
  const slab = (b, y, hole, mat, thick = SLAB, openings = []) => {
    const s = polyShape(corners(b));
    const cuts = openings.filter((o) => inside([o.reduce((a, p) => a + p[0], 0) / o.length,
                                                  o.reduce((a, p) => a + p[1], 0) / o.length], corners(b)));
    for (const hp of [...(b.holes ?? []), ...cuts]) {   // footprint holes (a hall around another building) + tall rooms
      const h = new THREE.Path();
      hp.forEach(([x, z], i) => (i ? h.lineTo(x, -z) : h.moveTo(x, -z)));
      h.closePath();
      s.holes.push(h);
    }
    if (hole && b.courtyard) { const h = new THREE.Path(); rect(h, b.courtyard.x + b.x, b.courtyard.z + b.z, b.courtyard.w, b.courtyard.d); s.holes.push(h); }
    const g = new THREE.ExtrudeGeometry(s, { depth: thick, bevelEnabled: false });
    g.rotateX(-Math.PI / 2);
    const m = new THREE.Mesh(g, mat);
    m.position.y = y;
    m.receiveShadow = true;
    return m;
  };
  const edges = (mesh, color = 0x445566, opacity = 0.6) => {
    mesh.add(new THREE.LineSegments(new THREE.EdgesGeometry(mesh.geometry, 20),
      new THREE.LineBasicMaterial({ color, transparent: true, opacity })));
  };
  const box = (x, z, w, d, y0, h, mat, parent, edgeOpacity = 0.35) => {
    const m = new THREE.Mesh(new THREE.BoxGeometry(w, h, d), mat);
    m.position.set(x, y0 + h / 2, z);
    edges(m, 0x8e9bb0, edgeOpacity);
    parent.add(m);
    return m;
  };

  // --- room labels: the room number as 3D letters standing out of the room's top face ---
  const TEXT_DEPTH = 0.25;      // how far the letters stick out (m)
  const textWhite = new THREE.MeshStandardMaterial({ color: 0xf8fafc, roughness: 0.45 });
  const textDark = new THREE.MeshStandardMaterial({ color: 0x1f2a38, roughness: 0.5 });
  // white letters by default; dark letters on white / very light rooms
  const textColor = (r) => {
    if (!r.text) return;
    const c = r.mesh.material.color, lum = 0.299 * c.r + 0.587 * c.g + 0.114 * c.b;
    r.text.material = lum > 0.82 ? textDark : textWhite;
  };
  const label3d = (font, r, h) => {
    const g = new TextGeometry(r.label ?? r.id, { font, size: 1, height: TEXT_DEPTH, curveSegments: 3, bevelEnabled: false });
    g.computeBoundingBox();
    const bb = g.boundingBox, tw = bb.max.x - bb.min.x, th = bb.max.y - bb.min.y;
    g.translate(-(bb.min.x + tw / 2), -(bb.min.y + th / 2), 0);   // centre in the plane, base at z = 0
    // text runs along `angle` (rooms on a curve) or along the longer side; size it to that side and the other one
    const along = r.angle !== undefined ? r.w : Math.max(r.w, r.d), across = r.angle !== undefined ? r.d : Math.min(r.w, r.d);
    const s = Math.min((along * 0.9) / tw, (across * 0.7) / th, 3.2 / th);  // fill ~90% of the room; letters ≤ 3.2 m
    const m = new THREE.Mesh(g, textWhite);
    m.scale.set(s, s, 1);                                          // depth stays TEXT_DEPTH
    m.rotation.x = -Math.PI / 2;                                   // lie flat, extruded upwards
    if (r.angle !== undefined) m.rotation.z = -r.angle;            // rooms along a curve: follow the room's axis
    else if (r.d > r.w) m.rotation.z = Math.PI / 2;                // run along the longer side
    m.position.y = h / 2;
    m.castShadow = false;   // no label shadows: through see-through rooms they read as a second copy
    return m;
  };

  // --- outside doors and legs (shared geometry: there are many doors) ---
  const doorParts = [
    [new THREE.BoxGeometry(0.3, 3.0, 2.8), new THREE.MeshStandardMaterial({ color: 0xf1f4f9, roughness: 0.6 }), 0.12, 1.5],
    [new THREE.BoxGeometry(0.4, 2.6, 2.1), new THREE.MeshStandardMaterial({ color: 0x34405a, roughness: 0.5 }), 0.2, 1.3],
  ];
  const pillarMat = new THREE.MeshStandardMaterial({ color: 0xb8c0cc, roughness: 0.8 });
  // coffee (green) and vending (red) machines: small boxes with a light front panel
  const machineBody = new THREE.BoxGeometry(0.8, 1.9, 1.1), machineFront = new THREE.BoxGeometry(0.05, 0.8, 0.75);
  const machineMat = { coffee: new THREE.MeshStandardMaterial({ color: 0x23a55a, roughness: 0.5 }),
                       vending: new THREE.MeshStandardMaterial({ color: 0xd63a32, roughness: 0.5 }) };
  const machineFrontMat = new THREE.MeshStandardMaterial({ color: 0xf4f6fa, roughness: 0.4 });
  const machines = new Map();   // "machine:Z:0" -> {mesh, data: {kind, x, z, floor, building, buildingName}}

  // Walls only face the outside: where another piece of building (this one or a neighbour) is right behind an edge
  // on a floor, that floor gets no wall there, so hallways between pieces stay open. Returns wall parts
  // [t0, t1, firstFloor, lastFloor] along the edge (t = 0..1).
  const pieces = buildings.flatMap((bd) => bd.blocks.map((bl) => ({ bl, pts: corners(bl), floors: bl.floors ?? bd.floors })));
  const coveredAt = (x, z, self) => {
    const out = new Set();
    for (const p of pieces) {
      if (p.bl === self || !inside([x, z], p.pts) || (p.bl.holes ?? []).some((h) => inside([x, z], h))) continue;
      for (const f of p.floors) out.add(f);
    }
    return out;
  };
  function outerWalls(b, pts, floors, [x0, z0], [x1, z1], len) {
    let nx = -(z1 - z0) / len, nz = (x1 - x0) / len;       // normal pointing out of this piece
    const mx = (x0 + x1) / 2, mz = (z0 + z1) / 2;
    if (inside([mx + nx * 0.3, mz + nz * 0.3], pts)) { nx = -nx; nz = -nz; }
    const n = Math.max(1, Math.round(len));                  // a probe about every metre along the edge
    const open = [];
    for (let k = 0; k < n; k++) {
      const t = (k + 0.5) / n, cov = coveredAt(x0 + (x1 - x0) * t + nx * 0.3, z0 + (z1 - z0) * t + nz * 0.3, b);
      open.push(floors.filter((f) => !cov.has(f)).join(","));
    }
    const out = [];
    for (let k = 0; k < n;) {
      let e = k;
      while (e < n && open[e] === open[k]) e++;
      const fl = open[k] ? open[k].split(",").map(Number) : [];
      for (let i = 0; i < fl.length;) {                      // consecutive floors make one wall
        let j = i;
        while (j + 1 < fl.length && fl[j + 1] === fl[j] + 1) j++;
        out.push([k / n, e / n, fl[i], fl[j]]);
        i = j + 1;
      }
      k = e;
    }
    return out;
  }

  // --- buildings ---
  const floorGroups = new Map();   // "V:1" -> Group (slab + rooms of that floor)
  const shells = [];               // per building: walls + roof
  const linkParts = [];            // bridges and corridors to other buildings: hidden when one building is shown
  const rooms = new Map();         // id -> {mesh, data, baseColor, badge, loud, building}
  const bounds = new THREE.Box3();
  const bBounds = new Map();       // building id -> Box3
  for (const bd of buildings) {
    const H = bd.floor_height, top = bd.floors.length * H;
    const bb = new THREE.Box3();
    bBounds.set(bd.id, bb);
    const shell = new THREE.Group();
    shells.push({ shell, building: bd });
    scene.add(shell);
    for (const f of bd.floors) {
      const g = new THREE.Group();
      for (const b of bd.blocks) {
        if ((b.open && f > 0) || (b.floors && !b.floors.includes(f))) continue;
        const openings = bd.rooms.filter((r) => r.floor < f && f < r.floor + (r.storeys ?? 1)).map(roomCorners);
        const s = slab(b, f * H, f > 1, slabMat, SLAB, openings);   // courtyards open above floor 1 (atrium floor)
        if (b.link) linkParts.push(s);
        g.add(s);
      }
      floorGroups.set(`${bd.id}:${f}`, g);
      scene.add(g);
    }
    for (const b of bd.blocks) {
      const fl = b.floors ?? bd.floors;                    // a piece spans its own floors (e.g. a bridge on floor 1)
      const bBase = Math.min(...fl) * H, bTop = (Math.max(...fl) + 1) * H;
      const roof = slab(b, bTop, true, roofMat, 0.5);
      edges(roof, 0x4b5768, 0.55);
      const part = b.link ? new THREE.Group() : shell;     // links (bridges, corridors) hide when one building is shown
      if (b.link) { shell.add(part); linkParts.push(part); }
      part.add(roof);
      const pts = corners(b);
      pts.forEach(([x0, z0], i) => {                       // glass walls along the footprint edges
        const [x1, z1] = pts[(i + 1) % pts.length], len = Math.hypot(x1 - x0, z1 - z0);
        if (len < 0.05) return;
        outerWalls(b, pts, fl, [x0, z0], [x1, z1], len).forEach(([t0, t1, f0, f1]) => {
          const a = (t0 + t1) / 2;
          const w = box(x0 + (x1 - x0) * a, z0 + (z1 - z0) * a, len * (t1 - t0), 0.3, f0 * H, (f1 - f0 + 1) * H, glass, part);
          w.rotation.y = -Math.atan2(z1 - z0, x1 - x0);
        });
      });
      const c = b.courtyard;
      if (c) {
        const cx = b.x + c.x, cz = b.z + c.z;
        box(cx, cz - c.d / 2, c.w, 0.3, H, top - H, glass, shell); box(cx, cz + c.d / 2, c.w, 0.3, H, top - H, glass, shell);
        box(cx - c.w / 2, cz, 0.3, c.d, H, top - H, glass, shell); box(cx + c.w / 2, cz, 0.3, c.d, H, top - H, glass, shell);
      }
      for (const [x, z] of pts) {                          // links don't count when framing one building
        (b.link ? bounds : bb).expandByPoint(new THREE.Vector3(x, bBase, z));
        (b.link ? bounds : bb).expandByPoint(new THREE.Vector3(x, bTop, z));
      }
    }
    bounds.union(bb);
    for (const c of bd.connectors ?? []) {
      box(c.x, c.z, c.w, c.d, 0, c.floors.length * H, glass, shell, 0.5);
    }
    for (const e of bd.entrances ?? []) pendingEntrances.push([bd, e, H]);   // drawn once badge() exists
    for (const d of bd.doors ?? []) {          // doors to the outside: a dark door leaf in a light frame on the wall
      const door = new THREE.Group();
      for (const [geo, mat, x, y] of doorParts) {
        const m = new THREE.Mesh(geo, mat);
        m.position.set(x, y, 0);
        door.add(m);
      }
      door.position.set(d.x, d.floor * H, d.z);
      door.rotation.y = -Math.atan2(d.dir[1], d.dir[0]);   // local +x points out of the door
      (floorGroups.get(`${bd.id}:${d.floor}`) ?? scene).add(door);
    }
    for (const [i, m] of (bd.machines ?? []).entries()) {
      const g = new THREE.Group();
      const body = new THREE.Mesh(machineBody, (machineMat[m.kind] ?? machineMat.coffee).clone());
      const id = `machine:${bd.id}:${i}`;
      body.userData.machineId = id;
      machines.set(id, { mesh: body, data: { ...m, id, building: bd.id, buildingName: bd.name } });
      body.position.y = 0.95 + SLAB;
      body.castShadow = true;
      const front = new THREE.Mesh(machineFront, machineFrontMat);
      front.position.set(0.42, 1.25 + SLAB, 0);
      g.add(body, front);
      g.position.set(m.x, m.floor * H, m.z);
      g.rotation.y = -Math.atan2(m.dir[1], m.dir[0]);   // the front (+x) faces away from the wall
      (floorGroups.get(`${bd.id}:${m.floor}`) ?? scene).add(g);
    }
    for (const p of bd.pillars ?? []) {        // legs under an overhanging upper floor, from the ground up to it
      const h = p.to_floor * H;
      const leg = new THREE.Mesh(new THREE.ExtrudeGeometry(polyShape(p.poly), { depth: h, bevelEnabled: false }), pillarMat);
      leg.rotation.x = -Math.PI / 2;
      leg.castShadow = true;
      edges(leg, 0x5b6676, 0.5);
      shell.add(leg);
    }
    for (const r of bd.rooms) {
      const isAtrium = r.type === "atrium", h = isAtrium ? 0.25 : (r.storeys ?? 1) * H - 0.8;   // tall halls span floors
      const mat = new THREE.MeshStandardMaterial({ color: TYPE_COLOR[r.type] ?? 0xcccccc, roughness: 0.7,
        transparent: true, opacity: isAtrium ? 0.75 : 0.92 });
      let geo;
      if (r.poly) {   // non-rectangular room (curved wing, fan-shaped hall): extrude its outline, centred on x,z
        const shape = polyShape(r.poly, r.x, r.z);
        for (const hp of r.holes ?? []) {   // a room around an open space (e.g. a reading hall around an atrium)
          const p = new THREE.Path();
          hp.forEach(([x, z], i) => (i ? p.lineTo(x - r.x, -(z - r.z)) : p.moveTo(x - r.x, -(z - r.z))));
          p.closePath();
          shape.holes.push(p);
        }
        geo = new THREE.ExtrudeGeometry(shape, { depth: h, bevelEnabled: false });
        geo.rotateX(-Math.PI / 2);
        geo.translate(0, -h / 2, 0);
      } else {
        geo = new THREE.BoxGeometry(Math.max(r.w - 0.25, 0.5), h, Math.max(r.d - 0.25, 0.5));
      }
      const mesh = new THREE.Mesh(geo, mat);
      mesh.position.set(r.x, r.floor * H + SLAB + h / 2, r.z);
      mesh.castShadow = true;
      mesh.userData.roomId = r.id;
      edges(mesh, 0x4b5768, 0.45);
      floorGroups.get(`${bd.id}:${r.floor}`).add(mesh);
      rooms.set(r.id, { mesh, data: r, baseColor: mat.color.getHex(), baseOpacity: mat.opacity, badge: null, loud: false, h, building: bd.id, text: null,
        baseY: mesh.position.y, hoverK: 0, statusColor: mat.color.clone() });
    }
  }

  // 3D labels are added once the font has loaded (the model is usable before that)
  new FontLoader().loadAsync(FONT_URL)
    .then((font) => { for (const r of rooms.values()) { r.text = label3d(font, r.data, r.h); r.mesh.add(r.text); textColor(r); } })
    .catch((e) => console.warn("Room labels unavailable:", e));

  // --- camera views: fit a box (whole campus or one building), optionally looking at one floor ---
  let anim = null;
  let touched = false;   // true once the user (or a fly-to a room) moved the camera: then a resize doesn't re-frame
  const flyTo = (pos, target, ms = 900) => {
    touched = true;
    anim = { t0: performance.now(), ms, p0: camera.position.clone(), q0: controls.target.clone(), p1: pos, q1: target };
  };
  // Fit the box into the canvas: the distance comes from the field of view and the canvas aspect, so the campus
  // is centred and whole at any size (the old fixed formula cut it off in wide, short containers).
  const VIEW_DIR = new THREE.Vector3(0.42, 0.6, 0.68).normalize();   // north shows ~40° right of up
  let lastArgs = null;   // the last box/floor framed, so a resize can frame it again
  const view = (box, floorY = null) => {
    lastArgs = [box.clone(), floorY];
    const c = box.getCenter(new THREE.Vector3());
    if (floorY !== null) c.setY(floorY);
    // Measure the box corners along the screen's right / up axes, then centre on them and step back until they fit.
    const fwd = VIEW_DIR.clone().negate();
    const right = new THREE.Vector3().crossVectors(fwd, camera.up).normalize();
    const up = new THREE.Vector3().crossVectors(right, fwd);
    const lo = new THREE.Vector3(Infinity, Infinity, Infinity), hi = lo.clone().negate();
    for (const x of [box.min.x, box.max.x]) for (const y of [box.min.y, box.max.y]) for (const z of [box.min.z, box.max.z]) {
      const d = new THREE.Vector3(x, y, z).sub(c);
      const q = new THREE.Vector3(d.dot(right), d.dot(up), d.dot(fwd));
      lo.min(q); hi.max(q);
    }
    c.addScaledVector(right, (lo.x + hi.x) / 2).addScaledVector(up, (lo.y + hi.y) / 2);
    const halfW = Math.max(hi.x - lo.x, 20) / 2, halfH = Math.max(hi.y - lo.y, 14) / 2;
    const vfov = THREE.MathUtils.degToRad(camera.fov);
    const hfov = 2 * Math.atan(Math.tan(vfov / 2) * camera.aspect);
    // nearer corners look bigger, so step back by part of the depth in front of the centre
    const dist = Math.max(halfW / Math.tan(hfov / 2), halfH / Math.tan(vfov / 2), 25) * 1.04 + Math.max(0, -lo.z) * 0.5;
    return { pos: c.clone().add(VIEW_DIR.clone().multiplyScalar(dist)), target: c };
  };
  const goTo = (v) => { flyTo(v.pos.clone(), v.target.clone()); touched = false; };
  const home = view(bounds);
  camera.position.copy(home.pos);
  controls.target.copy(home.target);
  controls.addEventListener("start", () => { touched = true; });

  // --- picking ---
  const ray = new THREE.Raycaster(), mouse = new THREE.Vector2();
  let clickCb = null, hoverCb = null, down = null;
  const pick = (ev) => {
    const r = renderer.domElement.getBoundingClientRect();
    mouse.set(((ev.clientX - r.left) / r.width) * 2 - 1, -((ev.clientY - r.top) / r.height) * 2 + 1);
    ray.setFromCamera(mouse, camera);
    const shown = [...rooms.values()].filter((x) => x.mesh.visible && x.mesh.parent.visible);
    // A room's badge (LIVE / OFFLINE, 55+) is drawn on top of everything, so it is checked first and counts as its room.
    const badgeHit = ray.intersectObjects(shown.filter((x) => x.badge).map((x) => x.badge), false)[0];
    if (badgeHit) return badgeHit.object.userData.roomId;
    const stuff = [...shown.map((x) => x.mesh), ...[...machines.values()].map((x) => x.mesh)
      .filter((m) => m.visible && m.parent.visible && m.parent.parent?.visible !== false)];
    const hit = ray.intersectObjects(stuff, false)[0];
    return hit ? hit.object.userData.roomId ?? hit.object.userData.machineId : null;
  };
  renderer.domElement.addEventListener("pointerdown", (e) => (down = [e.clientX, e.clientY]));
  renderer.domElement.addEventListener("pointerup", (e) => {
    if (down && Math.hypot(e.clientX - down[0], e.clientY - down[1]) < 5) { const id = pick(e); if (id && clickCb) clickCb(id); }
  });
  // Hover: bookable rooms and the coffee/vending machines react (glow, rooms lift a little) and show a pointer.
  let hovered = null;
  const setHover = (id, e) => {
    const r = id && rooms.get(id);
    const next = (r && r.data.bookable) || machines.has(id) ? id : null;
    renderer.domElement.style.cursor = next ? "pointer" : "";
    if (next !== hovered) { hovered = next; if (hoverCb) hoverCb(next, e); }
    else if (next && hoverCb) hoverCb(next, e);   // keep the tooltip following the pointer
  };
  renderer.domElement.addEventListener("pointermove", (e) => setHover(down ? null : pick(e), e));
  renderer.domElement.addEventListener("pointerleave", (e) => setHover(null, e));
  renderer.domElement.addEventListener("pointerup", () => { down = null; });

  // --- resize + loop ---
  const resize = () => {
    renderer.setSize(el.clientWidth, el.clientHeight);
    camera.aspect = el.clientWidth / el.clientHeight;
    camera.updateProjectionMatrix();
    if (!touched && !anim && lastArgs) {
      const v = view(...lastArgs);
      camera.position.copy(v.pos);
      controls.target.copy(v.target);
    }
  };
  new ResizeObserver(resize).observe(el);
  resize();
  let lastFrame = 0;
  renderer.setAnimationLoop((now) => {
    const dt = Math.min(0.1, (now - (lastFrame || now)) / 1000);
    lastFrame = now;
    if (route) moveRouteDot(dt);
    if (anim) {
      const k = Math.min(1, (now - anim.t0) / anim.ms), e = k < 0.5 ? 2 * k * k : 1 - (-2 * k + 2) ** 2 / 2;
      camera.position.lerpVectors(anim.p0, anim.p1, e);
      controls.target.lerpVectors(anim.q0, anim.q1, e);
      if (k === 1) anim = null;
    }
    const pulse = 0.35 + 0.35 * Math.sin(now / 180);
    const glow = 0.85;                                        // the selected room glows steadily (no blinking)
    for (const r of rooms.values()) {
      r.hoverK += ((r.data.id === hovered ? 1 : 0) - r.hoverK) * 0.18;   // smooth fade in and out
      if (r.hoverK < 0.002) r.hoverK = 0;
      const h = r.hoverK;
      r.mesh.material.color.copy(r.statusColor).lerp(HOVER_COLOR, 0.65 * h);
      // selected room: brightened in its own status colour (a ghost stays violet); the gold halo marks the selection
      if (r.data.id === highlight) r.mesh.material.emissive.copy(r.statusColor).multiplyScalar(0.35 * glow);
      else r.mesh.material.emissive.setRGB((r.loud ? pulse : 0) + 0.05 * h, 0.12 * h, 0.35 * h);
      r.mesh.position.y = r.baseY + 0.45 * h;
    }
    for (const [id, m] of machines) m.mesh.material.emissive.setRGB(...(id === hovered ? [0.25, 0.25, 0.25] : [0, 0, 0]));
    if (halo) {
      halo.scale.setScalar(1.06);
      halo.material.opacity = 0.32;
    }
    controls.update();
    renderer.render(scene, camera);
  });

  // --- walking route ("Take me there"): a bright line along corridors, over bridges and up the stairs, drawn over
  // everything so floors don't hide it; a white dot walks it again and again ---
  const ROUTE_LIFT = 1.1, ROUTE_SPEED = 16;                 // m above the floor; dot speed (m/s)
  const routeMat = new THREE.MeshBasicMaterial({ color: 0x2f5be0, depthTest: false, transparent: true, opacity: 0.92 });
  const routeDotMat = new THREE.MeshBasicMaterial({ color: 0xffffff, depthTest: false });
  const startMat = new THREE.MeshBasicMaterial({ color: 0x1f9d55, depthTest: false });
  let route = null;   // {group, pts: Vector3[], at: cumulative lengths, dot, t}
  const onTop = (m) => { m.renderOrder = 20; return m; };
  function clearRoute() {
    if (!route) return;
    scene.remove(route.group);
    route.group.traverse((o) => { if (o.geometry) o.geometry.dispose(); if (o.material?.map) { o.material.map.dispose(); o.material.dispose(); } });
    route = null;
  }
  function showRoute(r, { startLabel = "Start" } = {}) {
    clearRoute();
    const group = new THREE.Group();
    const pts = r.points.map(([x, z, , y]) => new THREE.Vector3(x, y + ROUTE_LIFT, z));
    const up = new THREE.Vector3(0, 1, 0);
    const at = [0];
    for (let i = 1; i < pts.length; i++) {
      const a = pts[i - 1], b = pts[i], len = a.distanceTo(b);
      at.push(at[i - 1] + len);
      if (len < 0.01) continue;
      const seg = onTop(new THREE.Mesh(new THREE.CylinderGeometry(0.45, 0.45, len, 10, 1, true), routeMat));
      seg.position.copy(a).add(b).multiplyScalar(0.5);
      seg.quaternion.setFromUnitVectors(up, b.clone().sub(a).normalize());
      group.add(seg);
    }
    for (const p of pts) {                                  // round joints at the corners
      const j = onTop(new THREE.Mesh(new THREE.SphereGeometry(0.45, 10, 8), routeMat));
      j.position.copy(p);
      group.add(j);
    }
    const start = onTop(new THREE.Mesh(new THREE.CylinderGeometry(1.4, 1.4, 0.3, 24), startMat));
    start.position.copy(pts[0]);
    group.add(start);
    const tag = badge(startLabel, "#1f9d55");
    tag.material.depthTest = false;
    tag.renderOrder = 21;
    tag.scale.multiplyScalar(2.2);
    tag.position.copy(pts[0]).add(new THREE.Vector3(0, 5, 0));
    group.add(tag);
    const dot = onTop(new THREE.Mesh(new THREE.SphereGeometry(0.9, 16, 12), routeDotMat));
    dot.renderOrder = 22;
    group.add(dot);
    scene.add(group);
    route = { group, pts, at, dot, t: 0 };
    moveRouteDot(0);
    // show the floors the route uses, from the whole campus, framed on the route
    buildingFilter = null;
    floorFilter = Math.max(...r.points.map((p) => p[2]));
    applyVisibility();
    const box = new THREE.Box3().setFromPoints(pts);
    box.expandByVector(new THREE.Vector3(20, 4, 20));
    goTo(view(box));
  }
  function moveRouteDot(dt) {
    const total = route.at[route.at.length - 1];
    route.t = (route.t + dt * ROUTE_SPEED) % (total + ROUTE_SPEED);   // a short pause at the end, then again
    const d = Math.min(route.t, total);
    let i = 1;
    while (i < route.at.length - 1 && route.at[i] < d) i++;
    const a = route.pts[i - 1], b = route.pts[i], seg = route.at[i] - route.at[i - 1];
    route.dot.position.lerpVectors(a, b, seg ? (d - route.at[i - 1]) / seg : 1);
  }

  // --- visibility state ---
  const DEFAULT_FLOOR = opts.floor ?? 1;   // the map opens on floor 1: the main entrance and the board room are there
  let highlight = null, halo = null, floorFilter = DEFAULT_FLOOR, buildingFilter = null,
    showOffices = opts.offices ?? true;   // offices show by default; the "Offices" button hides them
  // buildingFilter: null (everything) or a Set of building ids (one building, or a group such as "Lakeside")
  const inView = (id) => buildingFilter === null || buildingFilter.has(id);
  const filterBox = () => {
    if (!buildingFilter) return bounds;
    const b = new THREE.Box3();
    for (const id of buildingFilter) b.union(bBounds.get(id));
    return b;
  };
  const applyVisibility = () => {
    const hl = highlight && rooms.get(highlight);
    for (const [key, g] of floorGroups) {
      const [bid, f] = key.split(":");
      // a searched room is never covered: floors above it in its own building are hidden
      const coversTarget = hl && bid === hl.building && Number(f) > hl.data.floor;
      g.visible = inView(bid) && (floorFilter === null || Number(f) <= floorFilter) && !coversTarget;
    }
    for (const { shell, building } of shells) shell.visible = inView(building.id);   // the glass case stays when floors are hidden
    for (const p of linkParts) p.visible = !buildingFilter;
    for (const r of rooms.values()) {
      const isTarget = r.data.id === highlight;
      r.mesh.visible = isTarget || showOffices || !HIDDEN_BY_DEFAULT.has(r.data.type);
      r.mesh.material.opacity = hl && !isTarget ? 0.28 : r.baseOpacity;   // dim the rest while one room is highlighted
    }
  };
  const clearHighlight = () => {
    highlight = null;
    if (halo) { halo.parent.remove(halo); halo.geometry.dispose(); halo = null; }
  };
  applyVisibility();

  // The main entrance: a slim door frame on the wall, a small mat on the ground in front of it and a small tag.
  // Kept modest (thin, muted); it belongs to the building's ground floor, so it hides with the floor and building
  // filters.
  function addEntrance(bd, e, H) {
    const [dx, dz] = e.dir ?? [1, 0];
    const group = new THREE.Group();
    const blue = new THREE.MeshStandardMaterial({ color: 0x2f5be0, roughness: 0.45 });
    const part = (w, h, d, x, y, z, mat = blue) => {
      const m = new THREE.Mesh(new THREE.BoxGeometry(w, h, d), mat);
      m.position.set(x, y, z);
      m.castShadow = true;
      group.add(m);
    };
    const across = 6, height = 3.4, t = 0.4;                  // door opening width and height, frame thickness (m)
    part(t, height, t, 0.25, height / 2, -across / 2);           // frame posts and lintel on the wall
    part(t, height, t, 0.25, height / 2, across / 2);
    part(t, t, across + t, 0.25, height, 0);
    part(3.2, 0.22, across + 2, 1.6, height + 0.45, 0);           // canopy over the door
    part(4, 0.18, across + 1, 2, 0.09, 0,                         // landing in front of the door
      new THREE.MeshStandardMaterial({ color: 0x2f5be0, transparent: true, opacity: 0.45, depthWrite: false }));
    const tag = badge(entranceLabel, "#2f5be0");
    tag.scale.multiplyScalar(3);                             // three times a room badge
    tag.position.set(4, height + 4.5, 0);
    group.add(tag);
    const floor = e.floor ?? 0;
    group.position.set(e.x, floor * H, e.z);
    group.rotation.y = -Math.atan2(dz, dx);                  // local +x points out of the door
    (floorGroups.get(`${bd.id}:${floor}`) ?? scene).add(group);
  }

  // A badge floating over a room. With `chip`, a small drawing of the sensor board (a chip with pins and a camera
  // lens) comes first: it marks the room the real board watches.
  const badge = (text, color, chip = false) => {
    const c = document.createElement("canvas");
    const measure = c.getContext("2d");
    measure.font = "bold 44px system-ui, sans-serif";
    c.width = chip ? 384 : Math.max(256, Math.ceil(measure.measureText(text).width + 64));   // wide enough for the text
    c.height = 96;
    const x = c.getContext("2d");
    x.fillStyle = color; x.beginPath(); x.roundRect(4, 4, c.width - 8, 88, 40); x.fill();
    if (chip) {
      x.strokeStyle = "#fff"; x.lineWidth = 5; x.lineCap = "round";
      for (let i = 0; i < 4; i++) {                       // pins on the left and right
        const y = 30 + i * 12;
        x.beginPath(); x.moveTo(34, y); x.lineTo(44, y); x.moveTo(100, y); x.lineTo(110, y); x.stroke();
      }
      x.fillStyle = "#fff"; x.beginPath(); x.roundRect(44, 20, 56, 56, 8); x.fill();
      x.fillStyle = color; x.beginPath(); x.arc(72, 48, 13, 0, Math.PI * 2); x.fill();   // camera lens
      x.fillStyle = "#fff"; x.beginPath(); x.arc(72, 48, 5, 0, Math.PI * 2); x.fill();
    }
    x.fillStyle = "#fff"; x.font = "bold 44px system-ui, sans-serif"; x.textAlign = "center"; x.textBaseline = "middle";
    x.fillText(text, chip ? 236 : c.width / 2, 50);
    // the board's badge keeps the same size on screen at any zoom, so the sensor room is easy to spot
    const s = new THREE.Sprite(new THREE.SpriteMaterial({ map: new THREE.CanvasTexture(c), depthTest: false,
                                                          sizeAttenuation: !chip }));
    if (chip) s.scale.set(0.16, 0.04, 1);
    else s.scale.set(1.6 * c.width / 96, 1.6, 1);   // keeps the canvas proportions
    s.renderOrder = 10;
    return s;
  };
  for (const [bd, e, H] of pendingEntrances) addEntrance(bd, e, H);

  const north = input.north ?? [0, -1];
  // floor 1 if the visible building(s) have it, else everything
  const defaultFloor = () => buildings.some((bd) => inView(bd.id) && bd.floors.includes(DEFAULT_FLOOR)) ? DEFAULT_FLOOR : null;   // true north in the model (x east, z south), from gen_campus.py
  const api = {
    /** Touch screens: true = only two fingers move the map and one finger scrolls the page; false = one finger turns it. */
    twoFingerTouch(on) {
      controls.touches.ONE = on ? null : THREE.TOUCH.ROTATE;
      renderer.domElement.style.touchAction = on ? "pan-y" : "none";
    },
    /** Clockwise angle (radians) from the top of the screen to true north: the compass needle turns by it. */
    heading() {
      const fx = controls.target.x - camera.position.x, fz = controls.target.z - camera.position.z;
      const len = Math.hypot(fx, fz) || 1, ux = fx / len, uz = fz / len;
      return Math.atan2(-north[0] * uz + north[1] * ux, north[0] * ux + north[1] * uz);
    },
    /** Back to the standard view (the start angle) of what is shown now: the building and floor stay selected. */
    homeView() {
      clearHighlight();
      applyVisibility();
      const bd = buildings.find((x) => inView(x.id)) ?? buildings[0];
      goTo(view(filterBox(), floorFilter === null ? null : floorFilter * bd.floor_height + 1));
    },
    rooms: () => [...rooms.values()].map((r) => r.data),
    setStatus(id, { status, noise_class, live, board } = {}) {
      const r = rooms.get(id);
      if (!r) return false;
      r.statusColor.setHex(status && r.data.bookable ? STATUS_COLOR[status] ?? r.baseColor : r.baseColor);
      r.mesh.material.color.copy(r.statusColor);
      r.origOpacity ??= r.baseOpacity;
      r.baseOpacity = status === "unbookable" ? Math.min(r.origOpacity, 0.42) : r.origOpacity;
      r.mesh.material.opacity = r.baseOpacity;
      textColor(r);
      r.loud = noise_class === "loud";
      const kind = board ? (live ? "board-live" : "board-off") : live ? "live"
        : status === "unbookable" ? "locked" : null;   // the sensor room always has one
      if (kind !== r.badgeKind) {
        if (r.badge) { r.mesh.remove(r.badge); r.badge.material.map.dispose(); r.badge.material.dispose(); r.badge = null; }
        r.badgeKind = kind;
        if (kind) {
          r.badge = kind === "live" ? badge("● LIVE", "#e0483e") : kind === "locked" ? badge("🔒 55+", "#475569")
            : badge(kind === "board-live" ? "LIVE" : "OFFLINE", kind === "board-live" ? "#e0483e" : "#6b7280", true);
          r.badge.position.set(0, r.h / 2 + (kind === "live" ? 1.4 : 3.2), 0);
          r.badge.userData.roomId = r.data.id;   // clicking the badge acts like clicking the room
          r.mesh.add(r.badge);
        }
      }
      return true;
    },
    /** Highlight a room inside the model: it glows and pulses, the rest dims, the camera frames it with context. */
    focusRoom(id) {
      const norm = (v) => String(v ?? "").replace(/\s+/g, "").toLowerCase();   // "HS1" = "HS 1" = "hs 1"
      const key = [...rooms.keys()].find((k) => norm(k) === norm(id) || norm(rooms.get(k).data.label) === norm(id));
      if (!key) return false;
      clearHighlight();
      const r = rooms.get(key);
      if (buildingFilter && !buildingFilter.has(r.building)) buildingFilter = null;
      floorFilter = null;
      highlight = key;
      halo = new THREE.Mesh(r.mesh.geometry.clone(),
        new THREE.MeshBasicMaterial({ color: 0xffc94d, transparent: true, opacity: 0.3, depthWrite: false }));
      r.mesh.add(halo);
      applyVisibility();
      const c = r.mesh.position.clone(), s = Math.max(r.data.w, r.data.d, 14);
      flyTo(c.clone().add(new THREE.Vector3(s * 1.6, s * 2.2, s * 2.6)), c);
      return key;
    },
    buildings: () => buildings.map((bd) => ({ id: bd.id, name: bd.name, floors: bd.floors, group: bd.group ?? null })),
    /** Back to the current building (or the whole campus), all floors, nothing focused. */
    showAll() {
      clearHighlight();
      api.setFloor(defaultFloor());
    },
    /** Isolate one building (id like "V") or show all (null). Resets floor filter and focus. */
    setBuilding(id) {
      const ids = buildings.filter((bd) => bd.id === id || bd.group === id).map((bd) => bd.id);
      buildingFilter = id && ids.length ? new Set(ids) : null;
      clearHighlight();
      api.setFloor(defaultFloor());
      return buildingFilter ? id : null;
    },
    /** Show floors 0..n of the visible building(s), or all floors (null). */
    setFloor(n) {
      floorFilter = n === null || n === undefined ? null : Number(n);
      clearHighlight();
      applyVisibility();
      const box = filterBox();
      const bd = buildings.find((x) => inView(x.id)) ?? buildings[0];
      goTo(view(box, floorFilter === null ? null : floorFilter * bd.floor_height + 1));
    },
    floor: () => floorFilter,
    /** A coffee or vending machine by id ("machine:Z:0", as passed to onRoomClick / onRoomHover). */
    machine: (id) => machines.get(id)?.data ?? null,
    /** Draws a walking route from campus.json "routes" (start tag text in opts.startLabel); clearRoute() removes it. */
    showRoute(r, opts) { showRoute(r, opts); },
    clearRoute() { clearRoute(); },
    setOfficesVisible(v) { showOffices = !!v; applyVisibility(); },
    officesVisible: () => showOffices,
    onRoomClick(cb) { clickCb = cb; },
    onRoomHover(cb) { hoverCb = cb; },
  };
  if (opts.controls !== false) mountControls(el, api, opts.labels, opts.onSelect);
  return api;
}

// Built-in building / floor selector, so any page that embeds the map can switch floors without its own UI.
function mountControls(el, api, labels = {}, onSelect = null) {
  const L = { all: "All", allBuildings: "All buildings", allFloors: "All floors", everyFloor: "Show every floor",
    floor: "Floor {n}", floorTitle: "Floor {n} (floors above are hidden)", ...labels };
  if (getComputedStyle(el).position === "static") el.style.position = "relative";
  const box = document.createElement("div");
  box.style.cssText = "position:absolute;left:12px;bottom:12px;display:flex;flex-direction:column;gap:6px;" +
    "font:600 12px/1 'Instrument Sans',system-ui,sans-serif;z-index:5;pointer-events:none";
  el.appendChild(box);
  // Compass above the building/floor buttons: turns with the view so N always points to true north; letters stay
  // upright. Click it to go back to the standard view.
  const compass = document.createElement("button");
  compass.type = "button";
  compass.title = L.compassTitle ?? "Back to the standard view";
  compass.setAttribute("aria-label", compass.title);
  compass.style.cssText = "position:absolute;left:12px;top:12px;z-index:5;width:76px;height:76px;padding:0;border:0;" +
    "border-radius:50%;cursor:pointer;background:rgba(249,251,255,.94);" +
    "box-shadow:0 0 0 1px #e3e3e0,0 2px 6px rgba(20,30,60,.12);pointer-events:auto";
  const [lN, lE, lS, lW] = L.compass ?? ["N", "E", "S", "W"];
  compass.innerHTML = `<svg viewBox="-27 -27 54 54" width="76" height="76" aria-hidden="true">
    <g class="rose">
      <circle r="22" fill="none" stroke="#d6dbe5" stroke-width="1"/>
      <path d="M0 -17 L4.5 0 L0 2.5 L-4.5 0 Z" fill="#c8412f"/>
      <path d="M0 17 L4.5 0 L0 -2.5 L-4.5 0 Z" fill="#9aa3b5"/>
      ${[[lN, 0, -1, "#c8412f"], [lE, 1, 0, "#6d685d"], [lS, 0, 1, "#6d685d"], [lW, -1, 0, "#6d685d"]].map(([t, x, y, c]) =>
        `<text class="l" x="${x * 21}" y="${y * 21}" fill="${c}" font-size="9" font-weight="800" text-anchor="middle"
          dominant-baseline="central" font-family="'Instrument Sans',system-ui,sans-serif">${t}</text>`).join("")}
    </g></svg>`;
  compass.onclick = () => api.homeView?.();
  el.appendChild(compass);
  const rose = compass.querySelector(".rose");
  const letters = [...compass.querySelectorAll(".l")];
  let lastDeg = null;
  const spin = () => {
    if (api.heading && compass.isConnected) {
      const deg = Math.round(api.heading() * 180 / Math.PI * 10) / 10;
      if (deg !== lastDeg) {
        lastDeg = deg;
        rose.setAttribute("transform", `rotate(${deg})`);
        for (const t of letters) t.setAttribute("transform", `rotate(${-deg} ${t.getAttribute("x")} ${t.getAttribute("y")})`);
      }
    }
    requestAnimationFrame(spin);
  };
  spin();
  let building = null, floor = api.floor?.() ?? null;
  const row = () => {
    const r = document.createElement("div");
    r.style.cssText = "display:flex;gap:3px;flex-wrap:wrap;padding:3px;border-radius:4px;" +
      "background:rgba(249,251,255,.94);box-shadow:0 0 0 1px #e1e5ec;pointer-events:auto";
    box.appendChild(r);
    return r;
  };
  const bRow = row(), fRow = row(), oRow = row();
  const button = (parent, text, on, title, click) => {
    const b = document.createElement("button");
    b.textContent = text;
    b.title = title ?? "";
    b.style.cssText = "border:0;border-radius:3px;padding:6px 9px;cursor:pointer;font:inherit;" +
      (on ? "background:#2f5be0;color:#fff" : "background:transparent;color:#6d685d");
    b.onclick = click;
    parent.appendChild(b);
  };
  let offices = api.officesVisible?.() ?? true;
  const render = () => {
    bRow.replaceChildren(); fRow.replaceChildren(); oRow.replaceChildren();
    button(oRow, `${offices ? "✓ " : ""}${L.offices ?? "Offices"}`, offices, L.officesTitle ?? "Show or hide the offices",
      () => { offices = !offices; api.setOfficesVisible(offices); render(); });
    button(bRow, L.all, building === null, L.allBuildings, () => { building = api.setBuilding(null); floor = api.floor(); render(); });
    for (const b of api.buildings()) {
      button(bRow, b.id, building === b.id, b.name, () => { building = api.setBuilding(b.id); floor = api.floor(); render(); });
    }
    const floors = [...new Set(api.buildings().filter((b) => !building || b.id === building).flatMap((b) => b.floors))]
      .sort((a, b) => b - a);
    button(fRow, L.allFloors, floor === null, L.everyFloor, () => { floor = null; api.setFloor(null); render(); });
    for (const f of floors) {
      button(fRow, L.floor.replace("{n}", f), floor === f, L.floorTitle.replace("{n}", f), () => { floor = f; api.setFloor(f); render(); });
    }
    onSelect?.({ building, floor });   // e.g. the page keeps the selection in its address
  };
  // keep the selector in sync when the page calls the API directly
  for (const [name, after] of [["setBuilding", (id) => { building = id ?? null; floor = api.floor(); }],
                               ["setFloor", (_, n) => { floor = n === null || n === undefined ? null : Number(n); }],
                               ["showAll", () => { floor = api.floor(); }],
                               ["showRoute", () => { building = null; floor = api.floor(); }],
                               ["focusRoom", (key) => { if (!key) return; floor = null; if (building && key.split(".")[0] !== building) building = null; }]]) {
    const orig = api[name];
    api[name] = (...args) => { const res = orig(...args); after(res, args[0]); render(); return res; };
  }
  render();
}
