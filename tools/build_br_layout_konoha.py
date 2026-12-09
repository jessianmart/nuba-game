"""Recalcula o layout do BR (zona/spawns/baus) a partir da geometria da vila.

O layout antigo (`br_vila_layout.json`) foi feito por raycast no mapa "vista"
(sa00z antigo), que nao tem ruas. Agora que o mapa e a vila real (blocos
sa00a..sa00w), este script rasteriza os telhados/paredes no raio jogavel e
escolhe:

  * zoneCenter  -> maior praca livre perto do centro da vila
  * spawnRing   -> 10 pontos em ruas livres, distribuidos em volta da zona
  * chests      -> 12 pontos livres espalhados

Tambem grava um PNG de diagnostico (tools/br_layout_debug.png) com o raster de
obstaculos, a zona e os pontos, para conferir a olho.

Uso: python tools/build_br_layout_konoha.py [--radius 140] [--debug]
"""

import argparse
import json
import math
import os
import struct
import sys
import zlib

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

STAGE_JSON = os.path.join(ROOT, "public/assets/stage/arena/sa00z.json")
OUT = os.path.join(ROOT, "public/assets/data/br_vila_layout.json")
DEBUG_PNG = os.path.join(ROOT, "tools/br_layout_debug.png")

# Malhas que nao bloqueiam o chao (piso, grama rasteira, folhagem, ceu, agua).
FREE_WORDS = ("flo", "kusa", "grass", "hana", "leaf", "shadow", "sky", "cloud",
              "river", "water", "mizu")


def write_png_rgba(path, width, height, rgba):
    raw = bytearray()
    stride = width * 4
    for y in range(height):
        raw.append(0)
        raw.extend(rgba[y * stride:(y + 1) * stride])

    def chunk(ctype, data):
        return (struct.pack(">I", len(data)) + ctype + data +
                struct.pack(">I", zlib.crc32(ctype + data) & 0xFFFFFFFF))

    png = (b"\x89PNG\r\n\x1a\n" +
           chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)) +
           chunk(b"IDAT", zlib.compress(bytes(raw), 6)) +
           chunk(b"IEND", b""))
    with open(path, "wb") as fh:
        fh.write(png)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--radius", type=float, default=140.0)
    ap.add_argument("--cell", type=float, default=2.0)
    ap.add_argument("--debug", action="store_true")
    ap.add_argument("--zone-x", type=float, default=None)
    ap.add_argument("--zone-z", type=float, default=None)
    ap.add_argument("--probe", action="store_true",
                    help="lista os maiores discos livres por regiao (nao grava layout)")
    args = ap.parse_args()

    data = json.load(open(STAGE_JSON, encoding="utf-8"))
    scale = data.get("scale", 0.022)
    cell = args.cell
    R = args.radius
    n = int(math.ceil((R * 2) / cell)) + 1
    off = R

    occ = bytearray(n * n)  # 1 = construcao

    def tri2d(ax, az, bx, bz, cx, cz):
        return (bx - ax) * (cz - az) - (bz - az) * (cx - ax)

    def mark_tri(ax, az, bx, bz, cx, cz):
        minx = min(ax, bx, cx); maxx = max(ax, bx, cx)
        minz = min(az, bz, cz); maxz = max(az, bz, cz)
        if maxx < -R or minx > R or maxz < -R or minz > R:
            return
        i0 = max(0, int((minx + off) / cell)); i1 = min(n - 1, int((maxx + off) / cell))
        j0 = max(0, int((minz + off) / cell)); j1 = min(n - 1, int((maxz + off) / cell))
        area = tri2d(ax, az, bx, bz, cx, cz)
        if abs(area) < 1e-6:
            return
        for j in range(j0, j1 + 1):
            pz = (j + 0.5) * cell - off
            base = j * n
            for i in range(i0, i1 + 1):
                px = (i + 0.5) * cell - off
                w0 = tri2d(bx, bz, cx, cz, px, pz)
                w1 = tri2d(cx, cz, ax, az, px, pz)
                w2 = tri2d(ax, az, bx, bz, px, pz)
                if area > 0:
                    if w0 >= 0 and w1 >= 0 and w2 >= 0:
                        occ[base + i] = 1
                else:
                    if w0 <= 0 and w1 <= 0 and w2 <= 0:
                        occ[base + i] = 1

    meshes = 0
    for m in data["meshes"]:
        name = (m.get("name") or "").lower()
        if any(w in name for w in FREE_WORDS):
            continue
        p = m["positions"]
        idx = m.get("indices") or []
        if not p:
            continue
        meshes += 1
        verts = len(p) // 3
        tri_count = len(idx) // 3 if len(idx) >= 3 else verts // 3
        for t in range(tri_count):
            if len(idx) >= 3:
                a, b, c = idx[t * 3], idx[t * 3 + 1], idx[t * 3 + 2]
            else:
                a, b, c = t * 3, t * 3 + 1, t * 3 + 2
            if max(a, b, c) >= verts:
                continue
            ay = p[a * 3 + 1] * scale
            by = p[b * 3 + 1] * scale
            cy = p[c * 3 + 1] * scale
            if (ay + by + cy) / 3 < 1.5:  # detalhe de chao, nao predio
                continue
            ax, az = p[a * 3] * scale, p[a * 3 + 2] * scale
            bx, bz = p[b * 3] * scale, p[b * 3 + 2] * scale
            cx, cz = p[c * 3] * scale, p[c * 3 + 2] * scale
            mark_tri(ax, az, bx, bz, cx, cz)

    print(f"construcoes rasterizadas: {meshes} meshes")

    def free(x, z):
        i = int((x + off) / cell)
        j = int((z + off) / cell)
        if i < 0 or j < 0 or i >= n or j >= n:
            return False
        return occ[j * n + i] == 0

    def free_disc(x, z, rad):
        steps = max(8, int(rad / cell) * 3)
        if not free(x, z):
            return False
        for a in range(steps):
            ang = a * 2 * math.pi / steps
            for rr in (rad * 0.5, rad):
                if not free(x + math.cos(ang) * rr, z + math.sin(ang) * rr):
                    return False
        return True

    def free_corridor(x, z, dx, dz, length, width=1.6):
        """Corredor livre (rua) na direcao (dx,dz) — usado p/ camera e fuga."""
        d = math.hypot(dx, dz)
        if d < 1e-6:
            return False
        ux, uz = dx / d, dz / d
        px, pz = -uz, ux
        s = 2.0
        while s <= length:
            for w in (-width, 0.0, width):
                if not free(x + ux * s + px * w, z + uz * s + pz * w):
                    return False
            s += 1.0
        return True

    if args.probe:
        best = []
        Ri = int(R)
        for z in range(-Ri + 10, Ri - 9, 10):
            for x in range(-Ri + 10, Ri - 9, 10):
                rad = 0
                for cand in (24, 20, 16, 12, 9, 6, 4, 3):
                    if free_disc(x, z, cand):
                        rad = cand
                        break
                if rad:
                    best.append((rad, x, z))
        best.sort(key=lambda t: (-t[0], math.hypot(t[1], t[2])))
        for rad, x, z in best[:40]:
            print(f"  livre r={rad:2d} em ({x:4d},{z:4d})")
        return

    # 1) praca livre: maior disco vazio na vila ao sul do estadio
    if args.zone_x is not None and args.zone_z is not None:
        cx, cz = args.zone_x, args.zone_z
        print(f"zoneCenter forcado ({cx},{cz})  livre={free_disc(cx, cz, 4.0)}")
    else:
        best = None
        for z in range(50, 191, 2):
            for x in range(-130, 131, 2):
                for rad in (16, 13, 11, 9, 7):
                    if free_disc(x, z, rad):
                        score = rad - math.hypot(x, z - 120) * 0.02
                        if best is None or score > best[0]:
                            best = (score, x, z, rad)
                        break
        if best is None:
            print("sem praca livre — usando (0,120)")
            cx, cz = 0, 120
        else:
            _, cx, cz, _ = best
    print(f"zoneCenter ({cx},{cz})")

    def place_ring(count, r_min, r_max, clearance, seed_angle=0.0, radius_cycle=None,
                   corridor=0.0):
        """Distribui `count` pontos livres em anel, procurando angulo e raio.

        `corridor` exige uma rua livre na direcao radial externa (a camera nasce
        atras do jogador, olhando p/ o centro da zona).
        """
        pts = []
        for k in range(count):
            base_ang = seed_angle + k * 2 * math.pi / count
            chosen = None
            offsets = (0, 4, -4, 8, -8, 12, -12, 18, -18, 24, -24)
            radii = radius_cycle or [r_min + i * 1.0 for i in range(int(r_max - r_min) + 1)]
            if radius_cycle:
                # comeca em um raio diferente por indice para espalhar os pontos
                shift = k % len(radii)
                radii = radii[shift:] + radii[:shift]

            def ok(x, z):
                if not free_disc(x, z, clearance):
                    return False
                if any(math.hypot(x - px, z - pz) < clearance * 5 for px, pz in pts):
                    return False
                if corridor > 0 and not free_corridor(x, z, x - cx, z - cz, corridor):
                    return False
                return True

            for d_ang in offsets:
                ang = base_ang + math.radians(d_ang)
                for rr in radii:
                    x = cx + math.cos(ang) * rr
                    z = cz + math.sin(ang) * rr
                    if not ok(x, z):
                        continue
                    chosen = (x, z, rr, ang)
                    break
                if chosen:
                    break
            if not chosen:
                # varredura completa: ponto livre mais proximo do angulo pedido
                best_pt = None
                for rr in [r_min + i * 1.0 for i in range(int(r_max - r_min) + 1)]:
                    for d_ang in range(0, 360, 5):
                        ang = base_ang + math.radians(d_ang)
                        x = cx + math.cos(ang) * rr
                        z = cz + math.sin(ang) * rr
                        if not ok(x, z):
                            continue
                        best_pt = (x, z, rr, ang)
                        break
                    if best_pt:
                        break
                if best_pt:
                    chosen = best_pt
                else:
                    ang = base_ang
                    chosen = (cx + math.cos(ang) * r_max, cz + math.sin(ang) * r_max, r_max, ang)
                    print(f"    ! sem ponto livre para angulo {math.degrees(base_ang):.0f}")
            x, z, rr, ang = chosen
            pts.append((x, z))
            print(f"    ({x:6.1f},{z:6.1f})  r={rr:5.1f} ang={math.degrees(ang) % 360:5.1f}")
        return pts

    print("spawns:")
    spawn_pts = place_ring(10, 30, 58, 2.5, seed_angle=math.pi / 10, corridor=16.0)
    print("chests:")
    chest_pts = place_ring(12, 18, 58, 1.5, seed_angle=0.35,
                           radius_cycle=[22, 34, 46, 56, 28, 40, 50, 24, 36, 48, 30, 42],
                           corridor=6.0)

    ring = [{"x": round(x, 1), "z": round(z, 1),
             "angle": round((math.degrees(math.atan2(z - cz, x - cx)) + 360) % 360, 1),
             "r": round(math.hypot(x - cx, z - cz), 1)} for x, z in spawn_pts]
    chests = [{"x": round(x, 1), "z": round(z, 1)} for x, z in chest_pts]

    out = {
        "id": "br_vila",
        "arena": "sa00z",
        "source": "raster de telhados do mapa real da vila (tools/build_br_layout_konoha.py)",
        "zoneCenter": {"x": cx, "z": cz},
        "zoneRadiusStart": 65,
        "zoneRadiusMin": 6,
        "zonePhases": 6,
        "spawnRing": ring,
        "chests": chests,
        "notes": "spawns/baus em ruas livres da vila (sem colisao de predio)",
    }
    with open(OUT, "w", encoding="utf-8") as fh:
        json.dump(out, fh, indent=1, ensure_ascii=False)
    print(f"-> {os.path.relpath(OUT, ROOT)}")

    if args.debug:
        img = bytearray(n * n * 4)
        for j in range(n):
            for i in range(n):
                o = (j * n + i) * 4
                if occ[j * n + i]:
                    img[o:o + 4] = bytes((40, 40, 40, 255))
                else:
                    img[o:o + 4] = bytes((210, 200, 170, 255))
        def dot(x, z, col, rad=3):
            ii = int((x + off) / cell); jj = int((z + off) / cell)
            for dj in range(-rad, rad + 1):
                for di in range(-rad, rad + 1):
                    if di * di + dj * dj > rad * rad:
                        continue
                    i2, j2 = ii + di, jj + dj
                    if 0 <= i2 < n and 0 <= j2 < n:
                        o = (j2 * n + i2) * 4
                        img[o:o + 4] = bytes(col)
        for x, z in spawn_pts:
            dot(x, z, (220, 40, 40, 255), 3)
        for x, z in chest_pts:
            dot(x, z, (240, 170, 20, 255), 2)
        dot(cx, cz, (40, 120, 255, 255), 5)
        write_png_rgba(DEBUG_PNG, n, n, img)
        print(f"-> {os.path.relpath(DEBUG_PNG, ROOT)}")


if __name__ == "__main__":
    main()
