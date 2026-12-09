"""Monta o mapa jogavel da Vila da Folha (Konoha) a partir dos blocos do APK.

O `sa00z.xfbin` do stage2.awb e a variante "vista" (arvores + matte painting
achatado) - nao tem chao jogavel. A vila de verdade e montada pelos 23 blocos
`sa00a..sa00w` (cada um com piso `sa00Xflo00`, casas `sa00Xobj*`, ruas, props),
mas as texturas de piso/parede ficam no atlas global do `sa00z.xfbin`
(`sa00zflo001`, `sa00zobj100`...) e as de props no `sa00x/sa01x`.

Este script:
  1. le o atlas de texturas de sa00z + sa00x + sa01x + blocos;
  2. decodifica as texturas referenciadas para public/assets/stage/arena/konoha/;
  3. decodifica os 23 blocos (LOD2 por padrao) com os transforms por mesh;
  4. baixa o piso central (y=600 cm) para y=0 e grava sa00z.json.

Uso:
    python tools/build_konoha_from_blocks.py                 # LOD2 (62k tris)
    python tools/build_konoha_from_blocks.py --lod 1         # LOD1 (762k tris)
    python tools/build_konoha_from_blocks.py --blocks ce     # so alguns blocos
"""

import argparse
import base64
import json
import math
import os
import struct
import sys
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import tools.apk_inspect as ai  # noqa: E402
from tools.extract_moba_assets import (  # noqa: E402
    decode_ndp3_mesh, parse_nucc_chunks, write_png_rgba,
)
from tools.fix_stage_and_textures import decode_ntp3_etc2_clean  # noqa: E402
from tools.build_arena import (  # noqa: E402
    STAGE_SCALE, sanitize, should_drop_mesh, should_drop_texture,
)

BLOCKS = "abcdefghijklmnopqrstuvw"
GLOBAL_FILES = ("sa00z.xfbin", "sa00x.xfbin", "sa01x.xfbin")
ARENA_OUT = os.path.join(ROOT, "public/assets/stage/arena")
TEX_OUT = os.path.join(ARENA_OUT, "konoha")
OUT_JSON = os.path.join(ARENA_OUT, "sa00z.json")

# O piso do centro da vila (bloco c) fica em y=600 cm nos dados do jogo.
GROUND_Y_CM = 600.0

EXTRA_DROP = ("mask", "shadow", "normal", "height", "spec", "lightmap",
              "sky_cube", "indoor_cube", "window_sky")


def collect_materials(chunks, smaps, sci, stypes, snames, tex_chunks, stage_id=""):
    """Resolve cada material para a textura de COR do APK.

    O `build_arena` pega o primeiro candidato, mas na vila os materiais de LOD
    (`sa00llodtex00_l2`) referenciam DOIS mapas: o atlas global do bloco e o
    atlas LOD do proprio bloco (`sa00{l}lodtex00`). O primeiro e o "kit"
    compartilhado; o segundo e o atlas em que as ilhas de UV dessa malha estao
    de fato desenhadas. Pegar o primeiro deixava casas inteiras amostrando areas
    vazias (brancas) do atlas errado. Aqui preferimos o candidato cujo nome
    compartilha o maior prefixo com o nome do material (ex.: sa00llodtex00_l2 ->
    sa00llodtex00; sa00zflo008_a2 -> sa00zflo008) e caimos no primeiro em empate.
    """
    mat_to_tex = {}
    for tname, ch_name, cmap_idx, payload, pbase in chunks:
        if tname != "nuccChunkMaterial":
            continue
        n = len(payload) // 4
        if not n:
            continue
        u32s = struct.unpack(f">{n}I", payload[: n * 4])
        cands = []
        for u in u32s:
            gi = pbase + u
            if 0 <= gi < len(sci):
                si = sci[gi]
                if si < len(smaps):
                    ti, pi, ni = smaps[si]
                    if ti < len(stypes) and stypes[ti] == "nuccChunkTexture":
                        cand = snames[ni]
                        if cand in tex_chunks and not should_drop_texture(cand):
                            cands.append(cand)
        if not cands:
            continue
        if len(cands) > 1:
            low = ch_name.lower()
            best = max(cands, key=lambda c: len(os.path.commonprefix([low, c.lower()])))
            if len(os.path.commonprefix([low, best.lower()])) > len(os.path.commonprefix([low, cands[0].lower()])):
                cands = [best] + [c for c in cands if c != best]
        mat_to_tex[(pbase, cmap_idx)] = tex_chunks[cands[0]]
    return mat_to_tex


def load_stage2():
    z = zipfile.ZipFile(ai.APK_PATH)
    f = z.open("assets/data/sim/stage2.awb")
    cpk = ai.parse_utf(f.read(65536), 16)[0]
    f.seek(cpk["TocOffset"])
    toc = ai.parse_utf(f.read(cpk["TocSize"]), 16)
    return z, f, cpk, {r["FileName"].lower(): r for r in toc}


def read_file(z, f, cpk, toc, name):
    r = toc[name.lower()]
    f.seek(cpk["TocOffset"] + r["FileOffset"])
    return ai.decompress_crilayla(f.read(r["FileSize"]))


def drop_texture(name):
    low = name.lower()
    return should_drop_texture(name) or any(k in low for k in EXTRA_DROP)


def bake_occluders(meshes, cell=2.0, extent=220.0, min_y=4.0):
    """Grid 2D de obstaculos altos para a camera nao entrar dentro das casas.

    A camera em 3a pessoa nao tem colisao no engine; nas ruas da vila ela entra
    nas paredes. Rasterizamos aqui os triangulos acima de `min_y` (metros) e
    guardamos um bitset base64 no JSON - custo zero no load do jogo.
    """
    n = int(math.ceil(extent * 2 / cell)) + 1
    bits = bytearray((n * n + 7) // 8)
    off = extent

    def mark(ax, az, bx, bz, cx, cz):
        minx = min(ax, bx, cx); maxx = max(ax, bx, cx)
        minz = min(az, bz, cz); maxz = max(az, bz, cz)
        if maxx < -off or minx > off or maxz < -off or minz > off:
            return
        i0 = max(0, int((minx + off) / cell)); i1 = min(n - 1, int((maxx + off) / cell))
        j0 = max(0, int((minz + off) / cell)); j1 = min(n - 1, int((maxz + off) / cell))
        area = (bx - ax) * (cz - az) - (bz - az) * (cx - ax)
        if abs(area) < 1e-6:
            return
        for j in range(j0, j1 + 1):
            pz = (j + 0.5) * cell - off
            base = j * n
            for i in range(i0, i1 + 1):
                px = (i + 0.5) * cell - off
                w0 = (bx - px) * (cz - pz) - (bz - pz) * (cx - px)
                w1 = (cx - px) * (az - pz) - (cz - pz) * (ax - px)
                w2 = (ax - px) * (bz - pz) - (az - pz) * (bx - px)
                if area > 0:
                    if w0 >= 0 and w1 >= 0 and w2 >= 0:
                        k = base + i
                        bits[k >> 3] |= 1 << (k & 7)
                else:
                    if w0 <= 0 and w1 <= 0 and w2 <= 0:
                        k = base + i
                        bits[k >> 3] |= 1 << (k & 7)

    tri_total = 0
    for m in meshes:
        name = (m.get("name") or "").lower()
        if any(w in name for w in ("flo", "kusa", "grass", "shadow", "sky", "river", "water")):
            continue
        pos = m.get("positions") or []
        idx = m.get("indices") or []
        if not pos:
            continue
        verts = len(pos) // 3
        tri_count = len(idx) // 3 if len(idx) >= 3 else verts // 3
        for t in range(tri_count):
            if len(idx) >= 3:
                a, b, c = idx[t * 3], idx[t * 3 + 1], idx[t * 3 + 2]
            else:
                a, b, c = t * 3, t * 3 + 1, t * 3 + 2
            if max(a, b, c) >= verts:
                continue
            ay = pos[a * 3 + 1] * STAGE_SCALE
            by = pos[b * 3 + 1] * STAGE_SCALE
            cy = pos[c * 3 + 1] * STAGE_SCALE
            if (ay + by + cy) / 3 < min_y:
                continue
            mark(pos[a * 3] * STAGE_SCALE, pos[a * 3 + 2] * STAGE_SCALE,
                 pos[b * 3] * STAGE_SCALE, pos[b * 3 + 2] * STAGE_SCALE,
                 pos[c * 3] * STAGE_SCALE, pos[c * 3 + 2] * STAGE_SCALE)
            tri_total += 1

    return {
        "cell": cell,
        "minX": -off,
        "minZ": -off,
        "w": n,
        "h": n,
        "minY": min_y,
        "tris": tri_total,
        "bits": base64.b64encode(bytes(bits)).decode("ascii"),
    }


def build(lod="2", blocks=BLOCKS, write_textures=True, out_json=OUT_JSON,
          arena_id="sa00z", label="Vila Oculta da Folha (Konoha)", radius=140.0,
          with_backdrop=True):
    z, f, cpk, toc = load_stage2()
    tex_dir_rel = "arena/konoha"
    if write_textures:
        os.makedirs(TEX_OUT, exist_ok=True)

    # ------------------------------------------------------------------
    # 1) Carrega chunks de todos os arquivos (atlas + blocos)
    # ------------------------------------------------------------------
    sources = []  # (tag, chunks, smaps, sci, stypes, snames)
    for nm in GLOBAL_FILES:
        if nm.lower() not in toc:
            continue
        raw = read_file(z, f, cpk, toc, nm)
        sources.append((nm, *parse_nucc_chunks(raw)))
    block_sources = []
    for ch in blocks:
        nm = f"sa00{ch}lod{lod}.xfbin"
        if nm.lower() not in toc:
            print(f"  [{ch}] {nm} ausente")
            continue
        raw = read_file(z, f, cpk, toc, nm)
        parsed = parse_nucc_chunks(raw)
        sources.append((nm, *parsed))
        block_sources.append((ch, parsed))

    # ------------------------------------------------------------------
    # 2) Atlas global de texturas (nome -> caminho) + payloads
    # ------------------------------------------------------------------
    tex_map = {}
    tex_payload = {}
    for tag, chunks, smaps, sci, stypes, snames in sources:
        for tname, ch_name, cmap_idx, payload, pbase in chunks:
            if tname != "nuccChunkTexture" or b"NTP3" not in payload:
                continue
            if drop_texture(ch_name):
                continue
            tex_map[ch_name] = f"{tex_dir_rel}/{ch_name}.png"
            tex_payload.setdefault(ch_name, payload)

    # ------------------------------------------------------------------
    # 3) Decodifica somente as texturas que algum material referencia
    # ------------------------------------------------------------------
    refs = set()
    for tag, chunks, smaps, sci, stypes, snames in sources:
        for tname, ch_name, cmap_idx, payload, pbase in chunks:
            if tname != "nuccChunkMaterial":
                continue
            n = len(payload) // 4
            if not n:
                continue
            for u in struct.unpack(f">{n}I", payload[: n * 4]):
                gi = pbase + u
                if 0 <= gi < len(sci):
                    si = sci[gi]
                    if si < len(smaps):
                        ti, pi, ni = smaps[si]
                        if ti < len(stypes) and stypes[ti] == "nuccChunkTexture":
                            refs.add(snames[ni])

    saved = set()
    if write_textures:
        todo = [n for n in refs if n in tex_payload]
        print(f"  texturas referenciadas: {len(refs)} (decodificando {len(todo)})")
        for i, ch_name in enumerate(sorted(todo), 1):
            payload = tex_payload[ch_name]
            pos = payload.find(b"NTP3")
            low = ch_name.lower()
            dim = 1024  # teto de 1024px: sao as texturas nativas do stage (flo/obj ate 2048); a 512 o chao da vila ficava lavado
            try:
                w, h, rgba, _ = decode_ntp3_etc2_clean(payload, pos + 16, max_dim=dim)
            except Exception as exc:
                print(f"    ! textura {ch_name}: {exc}")
                continue
            if w and h:
                write_png_rgba(os.path.join(TEX_OUT, f"{ch_name}.png"), w, h, rgba)
                saved.add(ch_name)
            if i % 20 == 0:
                print(f"    ... {i}/{len(todo)}")

    # ------------------------------------------------------------------
    # 4) Geometria: blocos da vila (+ backdrop opcional do sa00z)
    # ------------------------------------------------------------------
    meshes = []
    minx = miny = minz = float("inf")
    maxx = maxy = maxz = float("-inf")

    def emit(chunks, smaps, sci, stypes, snames, tag, y_offset_cm, mesh_filter=None,
             min_top_cm=None):
        nonlocal minx, miny, minz, maxx, maxy, maxz
        coord_map = {}
        coord_by_name = {}
        for tname, ch_name, cmap_idx, payload, pbase in chunks:
            if tname != "nuccChunkCoord" or len(payload) < 36:
                continue
            trf = struct.unpack(">9f", payload[:36])
            coord_map[(pbase, ch_name)] = trf
            coord_by_name.setdefault(ch_name, trf)
        mat_to_tex = collect_materials(chunks, smaps, sci, stypes, snames,
                                       tex_map, stage_id=arena_id)
        added = tris = 0
        for tname, ch_name, cmap_idx, payload, pbase in chunks:
            if tname != "nuccChunkModel" or b"NDP3" not in payload:
                continue
            if should_drop_mesh(ch_name):
                continue
            if mesh_filter and not mesh_filter(ch_name):
                continue
            trf = coord_map.get((pbase, ch_name)) or coord_by_name.get(ch_name)
            try:
                subs = decode_ndp3_mesh(payload, ch_name, is_character=False,
                                        coord_transform=trf)
            except Exception as exc:
                print(f"    ! modelo {ch_name}: {exc}")
                continue
            for sm in subs:
                sm = sanitize(sm)
                if len(sm["positions"]) // 3 <= 3:
                    continue
                if should_drop_mesh(sm["name"]):
                    continue
                if any(abs(c) > 60000 for c in sm["positions"]):
                    continue
                tex = mat_to_tex.get((pbase, sm["mat_cmap"]))
                if not tex:
                    low = ch_name.lower()
                    for cand, cand_path in tex_map.items():
                        cl = cand.lower()
                        if cl in low or low in cl:
                            tex = cand_path
                            break
                sm["texture"] = tex
                pos = sm["positions"]
                for i in range(0, len(pos), 3):
                    pos[i + 1] += y_offset_cm
                # Cenário distante: descarta o que fica abaixo do chão (decalques
                # de sombra e o leito do rio do "vista"), que só geraria z-fight.
                if min_top_cm is not None and max(pos[1::3]) < min_top_cm:
                    continue
                for i in range(0, len(pos), 3):
                    x, y, zc = pos[i], pos[i + 1], pos[i + 2]
                    minx, maxx = min(minx, x), max(maxx, x)
                    miny, maxy = min(miny, y), max(maxy, y)
                    minz, maxz = min(minz, zc), max(maxz, zc)
                added += 1
                tris += len(sm["indices"]) // 3
                meshes.append(sm)
        print(f"  [{tag}] meshes {added:3d}  tris {tris:6d}")
        return added, tris

    for ch, parsed in block_sources:
        emit(*parsed, tag=ch, y_offset_cm=-GROUND_Y_CM)

    # Limites/colisao usam SO os blocos jogaveis; o cenario da vista e decorativo.
    block_mesh_count = len(meshes)
    block_bounds = (minx, miny, minz, maxx, maxy, maxz)

    # Backdrop: montanha Hokage / arvores gigantes / rio do sa00z. E a mesma
    # malha da "vista", mas alinhada ao chao dos blocos (offset de 600 cm).
    if with_backdrop:
        backdrop_re = ("hkg", "sec", "fou", "fri", "back", "rock", "kic", "kid",
                       "hasi", "river", "sky", "ki0", "ki00", "eda", "ha0")
        for tag, chunks, smaps, sci, stypes, snames in sources:
            if not tag.startswith("sa00z"):
                continue
            emit(chunks, smaps, sci, stypes, snames, tag=f"{tag}:backdrop",
                 y_offset_cm=-GROUND_Y_CM,
                 mesh_filter=lambda n: any(k in n.lower() for k in backdrop_re),
                 min_top_cm=0.0)

    verts = sum(len(m["positions"]) // 3 for m in meshes)
    tris = sum(len(m["indices"]) // 3 for m in meshes)

    def s(v):
        return round(v * STAGE_SCALE, 3)

    bounds = {
        "min": [s(block_bounds[0]), s(block_bounds[1]), s(block_bounds[2])],
        "max": [s(block_bounds[3]), s(block_bounds[4]), s(block_bounds[5])],
    }
    bounds["halfExtent"] = round(max(abs(bounds["min"][0]), abs(bounds["max"][0]),
                                     abs(bounds["min"][2]), abs(bounds["max"][2])), 2)

    data = {
        "id": arena_id,
        "name": arena_id,
        "label": label,
        "apkSource": (f"assets/data/sim/stage2.awb -> sa00a..sa00w lod{lod} "
                      f"+ atlas sa00z/sa00x/sa01x (MAPKonohaAct)"),
        "scale": STAGE_SCALE,
        "verts": verts,
        "tris": tris,
        "bounds": bounds,
        "radius": radius,
        "occluders": bake_occluders(meshes[:block_mesh_count]),
        "meshes": meshes,
    }
    os.makedirs(os.path.dirname(out_json), exist_ok=True)
    with open(out_json, "w", encoding="utf-8") as fh:
        json.dump(data, fh, separators=(",", ":"), allow_nan=False)
    size = os.path.getsize(out_json) / 1024 / 1024
    print(f"\n==> {os.path.relpath(out_json, ROOT)}")
    print(f"    meshes {len(meshes)}  verts {verts}  tris {tris}  texturas {len(saved)}")
    print(f"    occluders cell={data['occluders']['cell']} "
          f"grid={data['occluders']['w']}x{data['occluders']['h']} "
          f"tris={data['occluders']['tris']}")
    print(f"    bounds x[{bounds['min'][0]},{bounds['max'][0]}] "
          f"y[{bounds['min'][1]},{bounds['max'][1]}] "
          f"z[{bounds['min'][2]},{bounds['max'][2]}]  ({size:.2f} MB)")
    return data


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--lod", default="2", choices=("0", "1", "2"))
    ap.add_argument("--blocks", default=BLOCKS)
    ap.add_argument("--no-textures", action="store_true")
    ap.add_argument("--no-backdrop", action="store_true")
    ap.add_argument("--out", default=OUT_JSON)
    ap.add_argument("--id", default="sa00z")
    ap.add_argument("--radius", type=float, default=140.0)
    args = ap.parse_args()
    print(f"=== Konoha a partir dos blocos (lod{args.lod}) ===")
    build(lod=args.lod, blocks=args.blocks, write_textures=not args.no_textures,
          out_json=args.out, arena_id=args.id, radius=args.radius,
          with_backdrop=not args.no_backdrop)


if __name__ == "__main__":
    main()
