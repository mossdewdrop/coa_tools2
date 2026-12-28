"""Alpha Mesh (Auto)

Ported from the PSDImport addon's "Build Polygon Mesh From Alpha" algorithm.
Generates a polygon mesh directly from the alpha channel of the sprite texture
currently being edited in Edit Mesh mode, without manually drawing contours.

Exposed parameters match the PSDImport plugin:
    alpha_threshold, target_distance, long_edge_factor, winsorize_lim,
    dilation_size, fill_spacing_px, max_points, seed
"""

import math

import bpy
import bmesh
import numpy as np
from mathutils import Vector
from mathutils.geometry import delaunay_2d_cdt

from .. import functions

try:
    import numpy as _np  # noqa: F401
except Exception:
    _np = None


# =====================================================================
# image helpers
# =====================================================================


def _clamp01(v: float) -> float:
    if v <= 0.0:
        return 0.0
    if v >= 1.0:
        return 1.0
    return float(v)


def _find_image_from_material(mat) -> bpy.types.Image | None:
    if mat is None:
        return None
    if not getattr(mat, "use_nodes", False):
        return None
    nt = getattr(mat, "node_tree", None)
    if nt is None:
        return None
    for n in nt.nodes:
        if getattr(n, "type", "") != "TEX_IMAGE":
            continue
        img = getattr(n, "image", None)
        if img is not None:
            return img
    return None


def _find_image_from_object(obj) -> bpy.types.Image | None:
    if obj is None:
        return None
    img = _find_image_from_material(getattr(obj, "active_material", None))
    if img is not None:
        return img
    for slot in list(getattr(obj, "material_slots", []) or []):
        img = _find_image_from_material(getattr(slot, "material", None))
        if img is not None:
            return img
    return None


def _load_image_alpha(img: bpy.types.Image):
    try:
        w, h = int(img.size[0]), int(img.size[1])
    except Exception:
        return None
    if w <= 0 or h <= 0:
        return None

    try:
        channels = int(getattr(img, "channels", 4) or 4)
    except Exception:
        channels = 4
    if channels < 4:
        channels = 4

    try:
        px = np.array(img.pixels[:], dtype=np.float32)
    except Exception:
        return None
    expected = w * h * channels
    if px.size < expected:
        return None
    px = px[:expected]
    px = px.reshape((h, w, channels))
    alpha = px[:, :, 3].copy()
    return alpha, w, h


def _alpha_at_px(alpha: np.ndarray, x: float, y: float) -> float:
    h, w = int(alpha.shape[0]), int(alpha.shape[1])
    if w <= 1 or h <= 1:
        xi = int(max(0, min(w - 1, round(x))))
        yi = int(max(0, min(h - 1, round(y))))
        return float(alpha[yi, xi])

    x = float(max(0.0, min((w - 1), x)))
    y = float(max(0.0, min((h - 1), y)))
    x0 = int(math.floor(x))
    y0 = int(math.floor(y))
    x1 = min(w - 1, x0 + 1)
    y1 = min(h - 1, y0 + 1)
    tx = x - x0
    ty = y - y0

    a00 = float(alpha[y0, x0])
    a10 = float(alpha[y0, x1])
    a01 = float(alpha[y1, x0])
    a11 = float(alpha[y1, x1])

    a0 = (1.0 - tx) * a00 + tx * a10
    a1 = (1.0 - tx) * a01 + tx * a11
    return (1.0 - ty) * a0 + ty * a1


# =====================================================================
# mask / contour helpers
# =====================================================================


def _mask_bbox(mask: np.ndarray):
    ys, xs = np.nonzero(mask)
    if xs.size == 0 or ys.size == 0:
        return None
    return (int(xs.min()), int(ys.min()), int(xs.max()), int(ys.max()))


def _binary_dilate(mask: np.ndarray, size: int) -> np.ndarray:
    size = int(size)
    if size <= 1:
        return mask.astype(bool, copy=False)
    if size % 2 == 0:
        size += 1
    r = size // 2
    h, w = int(mask.shape[0]), int(mask.shape[1])
    if h <= 0 or w <= 0:
        return mask.astype(bool, copy=False)
    src = mask.astype(bool, copy=False)
    pad = np.pad(src, ((r, r), (r, r)), mode="constant", constant_values=False)
    out = np.zeros((h, w), dtype=bool)
    for dy in range(-r, r + 1):
        ys = r + dy
        ye = ys + h
        for dx in range(-r, r + 1):
            xs = r + dx
            xe = xs + w
            out |= pad[ys:ye, xs:xe]
            if out.all():
                return out
    return out


def _mask_to_directed_edges(mask: np.ndarray):
    h, w = int(mask.shape[0]), int(mask.shape[1])
    edges = []
    if h <= 0 or w <= 0:
        return edges
    m = mask.astype(bool, copy=False)
    for y in range(h):
        for x in range(w):
            if not bool(m[y, x]):
                continue
            if y == 0 or not bool(m[y - 1, x]):
                edges.append(((x, y), (x + 1, y)))
            if x == (w - 1) or not bool(m[y, x + 1]):
                edges.append(((x + 1, y), (x + 1, y + 1)))
            if y == (h - 1) or not bool(m[y + 1, x]):
                edges.append(((x + 1, y + 1), (x, y + 1)))
            if x == 0 or not bool(m[y, x - 1]):
                edges.append(((x, y + 1), (x, y)))
    return edges


def _dir_index(dx: int, dy: int):
    if dx == 1 and dy == 0:
        return 0
    if dx == 0 and dy == 1:
        return 1
    if dx == -1 and dy == 0:
        return 2
    if dx == 0 and dy == -1:
        return 3
    return None


def _pick_next_edge(prev, cur, candidates):
    in_dx = int(cur[0] - prev[0])
    in_dy = int(cur[1] - prev[1])
    in_i = _dir_index(in_dx, in_dy)
    if in_i is None:
        return candidates[0]

    best = None
    best_rank = None
    pref = (1, 0, 3, 2)
    for nxt in candidates:
        out_dx = int(nxt[0] - cur[0])
        out_dy = int(nxt[1] - cur[1])
        out_i = _dir_index(out_dx, out_dy)
        if out_i is None:
            continue
        turn = (out_i - in_i) % 4
        rank = pref.index(turn)
        if best_rank is None or rank < best_rank:
            best_rank = rank
            best = nxt
    return best if best is not None else candidates[0]


def _directed_edges_to_loops(edges):
    adj = {}
    for a, b in edges:
        adj.setdefault(a, []).append(b)

    used = set()
    loops = []
    for a, outs in adj.items():
        for b in outs:
            if (a, b) in used:
                continue
            start = a
            prev = a
            cur = b
            used.add((a, b))
            loop = [start, cur]
            for _ in range(len(edges) + 5):
                if cur == start:
                    break
                nxts = [n for n in adj.get(cur, []) if (cur, n) not in used]
                if not nxts:
                    break
                nxt = nxts[0] if len(nxts) == 1 else _pick_next_edge(prev, cur, nxts)
                used.add((cur, nxt))
                prev, cur = cur, nxt
                loop.append(cur)
                if cur == start:
                    break
            if len(loop) >= 4 and loop[0] == loop[-1]:
                loops.append(loop[:-1])
    return loops


def _winsorized_mean(values: np.ndarray, limits: float) -> float:
    a = np.asarray(values, dtype=np.float64)
    if a.size == 0:
        return 0.0
    a = a[np.isfinite(a)]
    if a.size == 0:
        return 0.0
    lim = float(max(0.0, min(0.49, limits)))
    if lim <= 0.0:
        return float(a.mean())
    s = np.sort(a)
    n = int(s.size)
    lo = int(math.floor(n * lim))
    hi = int(math.ceil(n * (1.0 - lim)))
    hi = max(lo + 1, min(n, hi))
    low_v = float(s[lo])
    high_v = float(s[hi - 1])
    clipped = np.clip(a, low_v, high_v)
    return float(clipped.mean())


def _sanitize_loop(loop, min_dist: float):
    if not loop:
        return loop
    min_dist = float(max(0.0, min_dist))
    if min_dist <= 0.0:
        return loop
    out = [loop[0]]
    for p in loop[1:]:
        dx = float(p[0] - out[-1][0])
        dy = float(p[1] - out[-1][1])
        if (dx * dx + dy * dy) >= (min_dist * min_dist):
            out.append(p)
    if len(out) >= 2:
        dx = float(out[0][0] - out[-1][0])
        dy = float(out[0][1] - out[-1][1])
        if (dx * dx + dy * dy) < (min_dist * min_dist):
            out.pop()
    return out


def _cf_point_line_distance(point: np.ndarray, start: np.ndarray, end: np.ndarray) -> float:
    if np.array_equal(start, end):
        return float(np.linalg.norm(point - start))
    return float(abs(np.cross(end - start, start - point)) / (np.linalg.norm(end - start) + 1e-12))


def _cf_find_furthest_point(points: np.ndarray, p1: np.ndarray, p2: np.ndarray):
    max_dist = -1.0
    furthest_point = None
    for point in points:
        d = _cf_point_line_distance(point.reshape(2), p1.reshape(2), p2.reshape(2))
        if d > max_dist:
            max_dist = d
            furthest_point = point
    return furthest_point


def _cf_is_segment_intersecting(mask: np.ndarray, p1: np.ndarray, p2: np.ndarray) -> bool:
    h, w = int(mask.shape[0]), int(mask.shape[1])
    v = (p2.astype(np.float64) - p1.astype(np.float64)).reshape(2)
    dist = float(np.linalg.norm(v))
    if dist <= 1e-9:
        return False
    steps = int(max(2, math.ceil(dist * 2.0)))
    for i in range(1, steps):
        t = float(i) / float(steps)
        x = float(p1[0]) + float(v[0]) * t
        y = float(p1[1]) + float(v[1]) * t
        xi = int(round(x))
        yi = int(round(y))
        if 0 <= xi < w and 0 <= yi < h and bool(mask[yi, xi]):
            return True
    return False


def _cf_resample_contour(contour: np.ndarray, target_distance: float) -> np.ndarray:
    target_distance = float(target_distance)
    if target_distance <= 0.0 or int(contour.shape[0]) < 2:
        return contour
    pts = contour.reshape((-1, 2)).astype(np.float64, copy=False)
    resampled = [pts[0]]
    distance_acc = 0.0
    n = int(pts.shape[0])
    for i in range(n):
        p1 = pts[i % n]
        p2 = pts[(i + 1) % n]
        seg_len = float(np.linalg.norm(p2 - p1))
        if seg_len < 1e-9:
            continue
        distance_acc += seg_len
        while distance_acc >= target_distance:
            overshoot = distance_acc - target_distance
            ratio = 1.0 - (overshoot / seg_len)
            new_point = p1 + ratio * (p2 - p1)
            resampled.append(new_point)
            distance_acc = overshoot
            p1 = new_point
            seg_len = float(np.linalg.norm(p2 - p1))
            if seg_len < 1e-9:
                break
    return np.asarray(resampled, dtype=np.float64).reshape((-1, 1, 2))


def _cf_refine_polygon_by_vertices(polygon_vertices: np.ndarray, raw_contour: np.ndarray, original_mask: np.ndarray):
    max_iterations = 100
    current_vertices = [v.reshape(2) for v in polygon_vertices.reshape((-1, 2))]
    raw = raw_contour.reshape((-1, 2)).astype(np.float64, copy=False)
    for _ in range(max_iterations):
        refined = False
        new_vertices_ordered = []
        for i in range(len(current_vertices)):
            p1 = np.asarray(current_vertices[i], dtype=np.float64)
            p2 = np.asarray(current_vertices[(i + 1) % len(current_vertices)], dtype=np.float64)
            new_vertices_ordered.append((float(p1[0]), float(p1[1])))
            if _cf_is_segment_intersecting(original_mask, p1, p2):
                refined = True
                dist1 = np.sum((raw - p1.reshape(1, 2)) ** 2, axis=1)
                start_idx = int(np.argmin(dist1))
                dist2 = np.sum((raw - p2.reshape(1, 2)) ** 2, axis=1)
                end_idx = int(np.argmin(dist2))

                sub_points = []
                n = int(raw.shape[0])
                path_len_forward = (end_idx - start_idx + n) % n
                path_len_backward = (start_idx - end_idx + n) % n
                if path_len_forward <= path_len_backward:
                    curr = start_idx
                    while curr != end_idx:
                        sub_points.append(raw[curr])
                        curr = (curr + 1) % n
                else:
                    curr = start_idx
                    while curr != end_idx:
                        sub_points.append(raw[curr])
                        curr = (curr - 1 + n) % n

                if sub_points:
                    furthest_pt = _cf_find_furthest_point(np.asarray(sub_points), p1, p2)
                    if furthest_pt is not None:
                        new_vertices_ordered.append((float(furthest_pt[0]), float(furthest_pt[1])))

        if not refined:
            break

        seen = set()
        current_vertices = []
        for v in new_vertices_ordered:
            vt = (int(round(v[0])), int(round(v[1])))
            if vt in seen:
                continue
            seen.add(vt)
            current_vertices.append(np.asarray(v, dtype=np.float64))
    return [(float(v[0]), float(v[1])) for v in current_vertices]


def _cf_project_point_to_contour(point: np.ndarray, raw_contour: np.ndarray):
    raw = raw_contour.reshape((-1, 2)).astype(np.float64, copy=False)
    p = np.asarray(point, dtype=np.float64).reshape((1, 2))
    d2 = np.sum((raw - p) ** 2, axis=1)
    idx = int(np.argmin(d2))
    return raw[idx]


def _cf_subdivide_long_edges(polygon, raw_contour: np.ndarray, long_edge_factor: float, winsorize_lim: float = 0.05):
    if len(polygon) < 3:
        return polygon
    pts = np.asarray(polygon, dtype=np.float64)
    nxt = np.roll(pts, -1, axis=0)
    lens = np.linalg.norm(pts - nxt, axis=1)
    if lens.size < 3:
        return polygon

    w = _winsorized_mean(lens, limits=winsorize_lim)
    if w < 1.0:
        w = 1.0
    long_edge_factor = float(max(1.0, long_edge_factor))
    thr = w * long_edge_factor

    final_poly = []
    for i in range(len(polygon)):
        p1 = pts[i]
        p2 = pts[(i + 1) % len(polygon)]
        final_poly.append((float(p1[0]), float(p1[1])))
        length = float(np.linalg.norm(p2 - p1))
        if length <= thr:
            continue
        num_segments = int(math.ceil(length / w))
        if num_segments < 2:
            continue
        for j in range(1, num_segments):
            interp = p1 + (p2 - p1) * (float(j) / float(num_segments))
            proj = _cf_project_point_to_contour(interp, raw_contour)
            final_poly.append((float(proj[0]), float(proj[1])))

    out = []
    seen = set()
    for p in final_poly:
        k = (int(round(p[0])), int(round(p[1])))
        if k in seen:
            continue
        seen.add(k)
        out.append(p)
    return out


def _point_in_loops_evenodd(pt, loops) -> bool:
    x = float(pt[0])
    y = float(pt[1])
    inside = False
    for loop in loops:
        n = len(loop)
        if n < 3:
            continue
        x0, y0 = loop[-1]
        for x1, y1 in loop:
            x0f = float(x0)
            y0f = float(y0)
            x1f = float(x1)
            y1f = float(y1)
            if (y0f > y) != (y1f > y):
                t = (y - y0f) / (y1f - y0f)
                xi = x0f + t * (x1f - x0f)
                if x < xi:
                    inside = not inside
            x0, y0 = x1, y1
    return inside


def _poisson_disk_in_mask(bbox, radius_px: float, max_points: int, seed: int, inside_fn):
    if bbox is None:
        return []
    min_x, min_y, max_x, max_y = bbox
    if max_x <= min_x or max_y <= min_y:
        return []

    radius_px = float(max(0.5, radius_px))
    k = 30
    rng = np.random.default_rng(int(seed) & 0xFFFFFFFF)

    w_dom = float(max_x - min_x)
    h_dom = float(max_y - min_y)

    cell_size = radius_px / math.sqrt(2.0)
    grid_w = int(math.ceil(w_dom / cell_size)) + 1
    grid_h = int(math.ceil(h_dom / cell_size)) + 1
    grid = -np.ones((grid_h, grid_w), dtype=np.int32)

    points = []
    active = []

    def grid_coords(pt):
        gx = int((pt[0] - min_x) / cell_size)
        gy = int((pt[1] - min_y) / cell_size)
        return gx, gy

    def fits(pt):
        if not (min_x <= pt[0] <= max_x and min_y <= pt[1] <= max_y):
            return False
        if not inside_fn(pt):
            return False

        gx, gy = grid_coords(pt)
        x0 = max(0, gx - 2)
        x1 = min(grid_w - 1, gx + 2)
        y0 = max(0, gy - 2)
        y1 = min(grid_h - 1, gy + 2)
        r2 = radius_px * radius_px
        for yy in range(y0, y1 + 1):
            for xx in range(x0, x1 + 1):
                pi = int(grid[yy, xx])
                if pi < 0:
                    continue
                q = points[pi]
                dx = pt[0] - q[0]
                dy = pt[1] - q[1]
                if (dx * dx + dy * dy) < r2:
                    return False
        return True

    max_points = int(max_points)

    while len(points) < max_points:
        if not active:
            seeded = False
            if not points:
                for _ in range(2000):
                    p0 = (float(rng.uniform(min_x, max_x)), float(rng.uniform(min_y, max_y)))
                    if inside_fn(p0):
                        points.append(p0)
                        active.append(0)
                        gx, gy = grid_coords(p0)
                        if 0 <= gx < grid_w and 0 <= gy < grid_h:
                            grid[gy, gx] = 0
                        seeded = True
                        break
            else:
                for _ in range(5000):
                    p0 = (float(rng.uniform(min_x, max_x)), float(rng.uniform(min_y, max_y)))
                    if fits(p0):
                        points.append(p0)
                        new_i = len(points) - 1
                        active.append(new_i)
                        gx, gy = grid_coords(p0)
                        if 0 <= gx < grid_w and 0 <= gy < grid_h:
                            grid[gy, gx] = new_i
                        seeded = True
                        break

            if not seeded:
                break

        while active and len(points) < max_points:
            ai = int(rng.integers(0, len(active)))
            idx = active[ai]
            base = points[idx]
            found = False
            for _ in range(k):
                ang = float(rng.uniform(0.0, math.tau))
                rad = float(rng.uniform(radius_px, 2.0 * radius_px))
                cand = (base[0] + rad * math.cos(ang), base[1] + rad * math.sin(ang))
                if not fits(cand):
                    continue
                points.append(cand)
                new_i = len(points) - 1
                active.append(new_i)
                gx, gy = grid_coords(cand)
                if 0 <= gx < grid_w and 0 <= gy < grid_h:
                    grid[gy, gx] = new_i
                found = True
                if len(points) >= max_points:
                    break
            if not found:
                active.pop(ai)

    return points


# =====================================================================
# uv -> local mapping (bmesh based, works in edit mode)
# =====================================================================


def _tri_contains(p: Vector, a: Vector, b: Vector, c: Vector, eps: float = 1e-10):
    v0 = b - a
    v1 = c - a
    v2 = p - a
    den = v0.x * v1.y - v1.x * v0.y
    if abs(den) < eps:
        return None
    inv = 1.0 / den
    u = (v2.x * v1.y - v1.x * v2.y) * inv
    v = (v0.x * v2.y - v2.x * v0.y) * inv
    w = 1.0 - u - v
    if (u >= -eps) and (v >= -eps) and (w >= -eps):
        return (w, u, v)
    return None


def _build_uv_to_local_mapper_bm(bm, base_sprite_vert_indices=None):
    """Build a mapper from UV space to local object space using the current
    edit-mesh geometry (fan-triangulated faces). Faces whose verts all belong
    to the coa_base_sprite group are preferred when available."""
    uv_layer = bm.loops.layers.uv.active
    if uv_layer is None:
        return None
    if len(bm.faces) == 0:
        return None

    def collect_tri_data(faces):
        tri_data = []
        for f in faces:
            loops = list(f.loops)
            if len(loops) < 3:
                continue
            l0 = loops[0]
            uv0 = Vector(l0[uv_layer].uv)
            v0 = Vector(l0.vert.co)
            for i in range(1, len(loops) - 1):
                la, lb = loops[i], loops[i + 1]
                uv1 = Vector(la[uv_layer].uv)
                uv2 = Vector(lb[uv_layer].uv)
                v1 = Vector(la.vert.co)
                v2 = Vector(lb.vert.co)
                min_u = min(uv0.x, uv1.x, uv2.x)
                max_u = max(uv0.x, uv1.x, uv2.x)
                min_v = min(uv0.y, uv1.y, uv2.y)
                max_v = max(uv0.y, uv1.y, uv2.y)
                tri_data.append((uv0, uv1, uv2, v0, v1, v2, min_u, min_v, max_u, max_v))
        return tri_data

    tri_data = None
    if base_sprite_vert_indices:
        base_faces = [
            f
            for f in bm.faces
            if all(v.index in base_sprite_vert_indices for v in f.verts)
        ]
        if base_faces:
            tri_data = collect_tri_data(base_faces)
    if not tri_data:
        tri_data = collect_tri_data(bm.faces)

    if not tri_data:
        return None

    def map_uv(uv: Vector):
        u = float(uv.x)
        v = float(uv.y)
        for uv0, uv1, uv2, v0, v1, v2, min_u, min_v, max_u, max_v in tri_data:
            if u < (min_u - 1e-6) or u > (max_u + 1e-6) or v < (min_v - 1e-6) or v > (max_v + 1e-6):
                continue
            bc = _tri_contains(uv, uv0, uv1, uv2)
            if bc is None:
                continue
            w0, w1, w2 = bc
            return v0 * w0 + v1 * w1 + v2 * w2
        uv0, uv1, uv2, v0, v1, v2, *_ = tri_data[0]
        bc = _tri_contains(uv, uv0, uv1, uv2)
        if bc is None:
            return v0.copy()
        w0, w1, w2 = bc
        return v0 * w0 + v1 * w1 + v2 * w2

    return map_uv


# =====================================================================
# mesh building (edit mode, keeps coa_base_sprite geometry)
# =====================================================================


def _cleanup_degenerate_islands(bm) -> int:
    bm.verts.ensure_lookup_table()
    if len(bm.verts) == 0:
        return 0

    min_x = min_y = min_z = float("inf")
    max_x = max_y = max_z = float("-inf")
    for v in bm.verts:
        co = v.co
        x, y, z = float(co.x), float(co.y), float(co.z)
        if x < min_x:
            min_x = x
        if y < min_y:
            min_y = y
        if z < min_z:
            min_z = z
        if x > max_x:
            max_x = x
        if y > max_y:
            max_y = y
        if z > max_z:
            max_z = z

    global_extent = max(max_x - min_x, max_y - min_y, max_z - min_z)
    eps = max(1e-12, float(global_extent) * 1e-9)

    visited = set()
    to_delete = set()

    for v in bm.verts:
        if v in visited:
            continue
        stack = [v]
        island = []
        isl = [float("inf")] * 3
        isl_max = [float("-inf")] * 3
        while stack:
            cur = stack.pop()
            if cur in visited:
                continue
            visited.add(cur)
            island.append(cur)
            co = cur.co
            for axis, val in enumerate((float(co.x), float(co.y), float(co.z))):
                if val < isl[axis]:
                    isl[axis] = val
                if val > isl_max[axis]:
                    isl_max[axis] = val
            for e in cur.link_edges:
                other = e.other_vert(cur)
                if other not in visited:
                    stack.append(other)

        if len(island) <= 2:
            to_delete.update(island)
            continue
        if all((isl_max[a] - isl[a]) <= eps for a in range(3)):
            to_delete.update(island)

    if not to_delete:
        return 0
    bmesh.ops.delete(bm, geom=list(to_delete), context="VERTS")
    return len(to_delete)


def _get_base_sprite_vert_indices(obj):
    base_group = obj.vertex_groups.get("coa_base_sprite")
    base_sprite_indices = set()
    if base_group is not None:
        for vert in obj.data.vertices:
            for group in vert.groups:
                if group.group == base_group.index:
                    base_sprite_indices.add(vert.index)
                    break
    return base_sprite_indices


def _delete_non_base_sprite_geometry(bm, obj):
    """Delete all editable geometry except the coa_base_sprite verts
    (same behaviour as the existing Automesh operator)."""
    base_sprite_indices = _get_base_sprite_vert_indices(obj)

    bm.verts.ensure_lookup_table()
    if base_sprite_indices:
        verts_to_remove = [v for v in bm.verts if v.index not in base_sprite_indices]
    else:
        verts_to_remove = list(bm.verts)
    if len(verts_to_remove) > 0:
        bmesh.ops.delete(bm, geom=verts_to_remove, context="VERTS")
        bm.verts.ensure_lookup_table()


def _build_mesh_from_uv_in_edit_mode(obj, uvs, tris, mapper) -> bool:
    me = obj.data
    if not me.is_editmode:
        bpy.ops.object.mode_set(mode="EDIT")
    bm = bmesh.from_edit_mesh(me)

    _delete_non_base_sprite_geometry(bm, obj)

    uv_layer = bm.loops.layers.uv.verify()
    bm_verts = []
    for uv in uvs:
        co = mapper(uv)
        bm_verts.append(bm.verts.new((co.x, co.y, co.z)))
    bm.verts.ensure_lookup_table()
    vert_to_i = {v: i for i, v in enumerate(bm_verts)}

    for a, b, c in tris:
        try:
            f = bm.faces.new((bm_verts[a], bm_verts[b], bm_verts[c]))
        except ValueError:
            continue
        for loop in f.loops:
            i = vert_to_i.get(loop.vert, 0)
            loop[uv_layer].uv = uvs[int(i)].xy

    _cleanup_degenerate_islands(bm)
    bmesh.update_edit_mesh(me)
    return True


# =====================================================================
# operator
# =====================================================================


class COATOOLS2_AlphaMeshSettings(bpy.types.PropertyGroup):
    alpha_threshold: bpy.props.FloatProperty(
        name="Alpha Threshold",
        default=0.5,
        min=0.0,
        max=1.0,
    )
    target_distance: bpy.props.FloatProperty(
        name="Target Distance (px)",
        default=25.0,
        min=0.0,
        soft_max=100.0,
    )
    long_edge_factor: bpy.props.FloatProperty(
        name="Long Edge Factor",
        default=3.0,
        min=1.0,
        soft_max=10.0,
    )
    winsorize_lim: bpy.props.FloatProperty(
        name="Winsorize Limit",
        default=0.49,
        min=0.0,
        max=0.49,
    )
    dilation_size: bpy.props.IntProperty(
        name="Dilation Size",
        default=10,
        min=1,
        max=63,
    )
    fill_spacing_px: bpy.props.FloatProperty(
        name="Fill Spacing (px)",
        default=30.0,
        min=0.5,
        soft_max=50.0,
    )
    max_points: bpy.props.IntProperty(
        name="Max Points",
        default=3000,
        min=100,
        max=500000,
    )
    seed: bpy.props.IntProperty(
        name="Seed",
        default=1,
        min=0,
        max=2**31 - 1,
    )


def register():
    bpy.utils.register_class(COATOOLS2_AlphaMeshSettings)
    bpy.types.Scene.coa_tools2_alpha_mesh = bpy.props.PointerProperty(
        type=COATOOLS2_AlphaMeshSettings
    )


def unregister():
    del bpy.types.Scene.coa_tools2_alpha_mesh
    bpy.utils.unregister_class(COATOOLS2_AlphaMeshSettings)


class COATOOLS2_OT_AlphaMeshAuto(bpy.types.Operator):
    """Build polygon mesh from the sprite texture alpha (no manual contour drawing)"""

    bl_idname = "coa_tools2.alpha_mesh_auto"
    bl_label = "Auto"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return (
            context.active_object is not None
            and context.active_object.type == "MESH"
        )

    def run_for_object(self, obj, s):
        img = _find_image_from_object(obj)
        if img is None:
            return False, "Image Texture not found in materials"

        loaded = _load_image_alpha(img)
        if loaded is None:
            return False, "Failed to read image pixels"
        alpha, img_w, img_h = loaded

        threshold = float(s.alpha_threshold)
        mask = alpha >= threshold
        bbox = _mask_bbox(mask)
        if bbox is None:
            return False, "No opaque region under threshold"

        dilated_mask = _binary_dilate(mask, int(s.dilation_size))
        edges = _mask_to_directed_edges(dilated_mask)
        raw_loops = _directed_edges_to_loops(edges)

        loops_px = []
        for raw_loop in raw_loops:
            if len(raw_loop) < 3:
                continue
            raw_contour = np.asarray(raw_loop, dtype=np.float64).reshape((-1, 1, 2))
            resampled = _cf_resample_contour(raw_contour, float(s.target_distance))
            refined = _cf_refine_polygon_by_vertices(resampled, raw_contour, mask)
            final_loop = _cf_subdivide_long_edges(
                refined,
                raw_contour,
                long_edge_factor=float(s.long_edge_factor),
                winsorize_lim=float(s.winsorize_lim),
            )
            final_loop = _sanitize_loop(final_loop, min_dist=0.25)
            if len(final_loop) >= 3:
                loops_px.append(final_loop)

        boundary_pts_px = []
        for loop_px in loops_px:
            boundary_pts_px.extend(loop_px)

        w = float(img_w)
        h = float(img_h)

        def inside_fn(pt) -> bool:
            if loops_px:
                return _point_in_loops_evenodd(pt, loops_px)
            return _alpha_at_px(alpha, float(pt[0]), float(pt[1])) >= threshold

        boundary_count = len(boundary_pts_px)
        boundary_uvs = [Vector((p[0] / w, p[1] / h)) for p in boundary_pts_px]

        boundary_edges = []
        cursor = 0
        for loop_px in loops_px:
            n = len(loop_px)
            if n < 3:
                continue
            for i in range(n):
                boundary_edges.append((cursor + i, cursor + ((i + 1) % n)))
            cursor += n

        if boundary_edges and len(boundary_uvs) >= 3:
            deg = [0] * len(boundary_uvs)
            for a, b in boundary_edges:
                if 0 <= a < len(boundary_uvs) and 0 <= b < len(boundary_uvs):
                    deg[a] += 1
                    deg[b] += 1
            if any(d != 2 for d in deg):
                return False, "Boundary edges are not fully connected"
            try:
                delaunay_2d_cdt(boundary_uvs, boundary_edges, [], 1, 1e-6, False)
            except Exception as e:
                return False, f"Constrained triangulation failed: {e}"

        bbox_for_fill = bbox
        if bbox_for_fill is not None:
            min_x, min_y, max_x, max_y = bbox_for_fill
            bbox_for_fill = (min_x, min_y, max_x + 1, max_y + 1)

        fill_pts_px = _poisson_disk_in_mask(
            bbox=bbox_for_fill,
            radius_px=float(s.fill_spacing_px),
            max_points=int(s.max_points),
            seed=int(s.seed),
            inside_fn=inside_fn,
        )

        fill_uvs = [Vector((p[0] / w, p[1] / h)) for p in fill_pts_px]
        vert_coords = boundary_uvs + fill_uvs

        if len(vert_coords) < 3:
            return False, "Not enough sample points"

        out_type = 1 if boundary_edges else 0
        try:
            out_verts, _out_edges, out_faces, *_ = delaunay_2d_cdt(
                vert_coords, boundary_edges, [], out_type, 1e-6, False
            )
        except Exception as e:
            return False, f"Delaunay triangulation failed: {e}"

        kept = []
        out_uvs = list(out_verts)
        for f in out_faces:
            if len(f) != 3:
                continue
            a, b, c = int(f[0]), int(f[1]), int(f[2])
            uv_c = (out_uvs[a] + out_uvs[b] + out_uvs[c]) * (1.0 / 3.0)
            pt_px = (float(uv_c.x) * w, float(uv_c.y) * h)
            if inside_fn(pt_px):
                kept.append((a, b, c))

        if len(kept) == 0:
            return False, "All triangles were filtered out"

        # build the mesh in edit mode, mapping UVs to local space using the
        # current edit-mesh geometry (base sprite plane provides the mapping)
        me = obj.data
        was_editmode = me.is_editmode
        if not was_editmode:
            bpy.ops.object.mode_set(mode="EDIT")
        bm = bmesh.from_edit_mesh(me)
        mapper = _build_uv_to_local_mapper_bm(bm, _get_base_sprite_vert_indices(obj))
        if mapper is None:
            if not was_editmode:
                bpy.ops.object.mode_set(mode="OBJECT")
            return False, "Mesh build failed (requires UVs)"

        ok = _build_mesh_from_uv_in_edit_mode(obj, out_uvs, kept, mapper)

        if obj is not None and hasattr(obj.data, "coa_tools2"):
            obj.data.coa_tools2.hide_base_sprite = True
        functions.hide_base_sprite(obj)

        if not was_editmode:
            bpy.ops.object.mode_set(mode="OBJECT")

        if not ok:
            return False, "Mesh build failed"

        return (
            True,
            f"Done: Boundary points {boundary_count}, Fill points {len(fill_pts_px)}, Triangles {len(kept)}",
        )

    def execute(self, context):
        obj = context.active_object
        if obj is None or obj.type != "MESH":
            self.report({"ERROR"}, "Please select a Mesh object")
            return {"CANCELLED"}

        s = getattr(context.scene, "coa_tools2_alpha_mesh", None)
        if s is None:
            self.report({"ERROR"}, "Alpha Mesh settings not registered")
            return {"CANCELLED"}

        ok, msg = self.run_for_object(obj, s)
        if not ok:
            self.report({"WARNING"}, f"{obj.name}: {msg}")
            return {"CANCELLED"}

        # notify the running edit_mesh modal operator to re-sync
        wm = context.window_manager
        wm["coa_tools2_automesh_nonce"] = int(wm.get("coa_tools2_automesh_nonce", 0)) + 1

        self.report({"INFO"}, f"{obj.name}: {msg}")
        return {"FINISHED"}
