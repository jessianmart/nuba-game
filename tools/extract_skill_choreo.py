# -*- coding: utf-8 -*-
"""W-SKL: extrai as COREOGRAFIAS FK completas das skills do APK/Storm.

Por herói: sequência contínua completa de segmentos (startup, sprint/dash, hit, recovery)
sem truncagem no windup:
  jutsu  <- skl1 (e.g. cha10 + cha11 + cha12 + cha13)
  jutsu2 <- skl2 (e.g. cha20 + cha21...)
  ult    <- ougi cinematográfico completo do Storm

Bind pose (Clump/Coords/parents) vem do {cid}bod1.xfbin no data.awb do APK;
os Anm vêm direto dos data_spc_{cid}skl{1,2,3}.xfbin do REPO (xfbin com sci/smaps
próprios). Clips gravados com fps=60 — o game.js usa clip.fps || 24.
Merge cirúrgico em public/assets/data/animations.json (substitui jutsu/jutsu2/ult).
"""
import io as _io
import json
import struct
import sys
import zipfile

sys.path.insert(0, '.')
from tools.apk_inspect import APK_PATH, parse_utf, decompress_crilayla
from tools.extract_moba_assets import parse_nucc_chunks
from tools.test_fk_anm_pose import parse_full_anm, evaluate_fk
from tools.extract_all_storm_skills import (
    bake_fk_clip_to_threejs, nucc_vec_to_three, CANONICAL_SUFFIX, DATABOOK_HEIGHTS_CM, CM_TO_WORLD,
)

ANIM_JSON = 'public/assets/data/animations.json'
ROSTER = ['1nrt', '1ssk', '1skr', '1kks', '1roc', '1itc', '1gar', '1hnt', '1nej', '1jry', '1tnd', '1orc']

SKILL_CHOREO_MAP = {
    '1nrt': {
        'jutsu': [('skl1', '1nrtcha10'), ('skl1', '1nrtcha11'), ('skl1', '1nrtcha12'), ('skl1', '1nrtcha13'), ('skl1', '1nrtcha15')],
        'jutsu2': [('skl2', '1nrtcha20'), ('skl2', '1nrtcha24'), ('skl2', '1nrtcha25')],
        'ult': [('skl1', '1nrtcha10'), ('skl1', '1nrtcha11'), ('skl1', '1nrtcha12'), ('skl1', '1nrtcha14'), ('skl1', '1nrtcha15')]
    },
    '1ssk': {
        'jutsu': [('skl1', '1sskcha10')],
        'jutsu2': [('skl2', '1sskcha20')],
        'ult': [('skl3', '1sskcha30'), ('skl3', '1sskcha31'), ('skl3', '1sskcha32'), ('skl3', '1sskcha34'), ('skl3', '1sskcha37')]
    },
    '1skr': {
        'jutsu': [('skl1', '1skrcha10'), ('skl1', '1skrcha11'), ('skl1', '1skrcha12'), ('skl1', '1skrcha13'), ('skl1', '1skrcha15')],
        'jutsu2': [('skl2', '1skrcha20')],
        'ult': [('skl1', '1skrcha10'), ('skl1', '1skrcha11'), ('skl1', '1skrcha12'), ('skl1', '1skrcha14'), ('skl1', '1skrcha15')]
    },
    '1kks': {
        'jutsu': [('skl1', '1kkscha10'), ('skl1', '1kkscha11'), ('skl1', '1kkscha12'), ('skl1', '1kkscha13'), ('skl1', '1kkscha15')],
        'jutsu2': [('skl2', '1kkscha20')],
        'ult': [('skl4', '1kkscha40'), ('skl4', '1kkscha42'), ('skl1', '1kkscha14')]
    },
    '1roc': {
        'jutsu': [('skl1', '1roccha10')],
        'jutsu2': [('skl2', '1roccha20'), ('skl2', '1roccha21'), ('skl2', '1roccha22'), ('skl2', '1roccha23'), ('skl2', '1roccha25')],
        'ult': [('skl2', '1roccha20'), ('skl2', '1roccha21'), ('skl2', '1roccha22'), ('skl2', '1roccha24'), ('skl2', '1roccha25')]
    },
    '1itc': {
        'jutsu': [('skl1', '1itccha10')],
        'jutsu2': [('skl2', '1itccha20')],
        'ult': [('skl2', '1itccha20'), ('skl1', '1itccha10')]
    },
    '1gar': {
        'jutsu': [('skl1', '1garcha10')],
        'jutsu2': [('skl2', '1garcha20'), ('skl2', '1garcha22')],
        'ult': [('skl2', '1garcha20'), ('skl2', '1garcha22'), ('skl1', '1garcha10')]
    },
    '1hnt': {
        'jutsu': [('skl1', '1hntcha10')],
        'jutsu2': [('skl2', '1hntcha20'), ('skl2', '1hntcha21')],
        'ult': [('skl1', '1hntcha10'), ('skl2', '1hntcha20'), ('skl2', '1hntcha21')]
    },
    '1nej': {
        'jutsu': [('skl1', '1nejcha10'), ('skl1', '1nejcha11'), ('skl1', '1nejcha13'), ('skl1', '1nejcha14'), ('skl1', '1nejcha15')],
        'jutsu2': [('skl2', '1nejcha20')],
        'ult': [('skl1', '1nejcha10'), ('skl1', '1nejcha11'), ('skl1', '1nejcha13'), ('skl1', '1nejcha14'), ('skl1', '1nejcha15')]
    },
    '1jry': {
        'jutsu': [('skl1', '1jrycha10'), ('skl1', '1jrycha11'), ('skl1', '1jrycha12'), ('skl1', '1jrycha13'), ('skl1', '1jrycha15')],
        'jutsu2': [('skl2', '1jrycha20'), ('skl2', '1jrycha21'), ('skl2', '1jrycha22')],
        'ult': [('skl1', '1jrycha10'), ('skl1', '1jrycha11'), ('skl1', '1jrycha12'), ('skl1', '1jrycha14'), ('skl1', '1jrycha15')]
    },
    '1tnd': {
        'jutsu': [('skl1', '1tndcha10'), ('skl1', '1tndcha11'), ('skl1', '1tndcha12'), ('skl1', '1tndcha13')],
        'jutsu2': [('skl2', '1tndcha20'), ('skl2', '1tndcha21'), ('skl2', '1tndcha22'), ('skl2', '1tndcha23'), ('skl2', '1tndcha25')],
        'ult': [('skl2', '1tndcha20'), ('skl2', '1tndcha21'), ('skl2', '1tndcha22'), ('skl2', '1tndcha24'), ('skl2', '1tndcha25')]
    },
    '1orc': {
        'jutsu': [('skl1', '1orccha10')],
        'jutsu2': [('skl2', '1orccha20')],
        'ult': [('skl1', '1orccha11')]
    }
}


def load_anm_from_repo(cid, suffix, chunk_name):
    """Decodifica um chunk Anm de um xfbin skl do repo. Retorna (nf, lp, r_trks, p_trks) ou None."""
    path = f'public/assets/data/spc/data_spc_{cid}{suffix}.xfbin'
    try:
        raw = _io.open(path, 'rb').read()
    except FileNotFoundError:
        return None
    chunks, smaps, sci, stypes, snames = parse_nucc_chunks(raw)
    for tname, ch_name, cmap, pay, pbase in chunks:
        if tname == 'nuccChunkAnm' and ch_name == chunk_name:
            nf, lp, r_trks, p_trks = parse_full_anm(pay, pbase, sci, smaps, stypes, snames)
            return nf, lp, r_trks, p_trks
    return None


def main():
    anims = json.load(_io.open(ANIM_JSON, encoding='utf-8'))

    with zipfile.ZipFile(APK_PATH, 'r') as z:
        with z.open('assets/data/sim/data.awb') as f_dat:
            cpk = parse_utf(f_dat.read(65536), 16)[0]
            f_dat.seek(cpk['TocOffset'])
            toc = parse_utf(f_dat.read(cpk['TocSize']), 16)
            toc_map = {r['FileName'].lower(): r for r in toc}

            for cid in ROSTER:
                skills_def = SKILL_CHOREO_MAP.get(cid)
                if not skills_def:
                    continue

                # ---- bind pose do bod1 (APK) ----
                rb = toc_map.get(f'{cid}bod1.xfbin')
                if not rb:
                    print(f'{cid}: bod1 ausente no APK — SKIP')
                    continue
                f_dat.seek(cpk['TocOffset'] + rb['FileOffset'])
                raw_b = decompress_crilayla(f_dat.read(rb['FileSize']))
                chunks_b, _, _, _, _ = parse_nucc_chunks(raw_b)
                char_pbase = next(
                    (c[4] for c in chunks_b if c[0] == 'nuccChunkClump' and c[1].lower().startswith(cid)),
                    next(c[4] for c in chunks_b if c[0] == 'nuccChunkClump'),
                )
                coords = [(c[1], struct.unpack('>9f', c[3][:36])) for c in chunks_b if c[0] == 'nuccChunkCoord' and c[4] == char_pbase]
                clump_pay = next(c[3] for c in chunks_b if c[0] == 'nuccChunkClump' and c[4] == char_pbase)
                _, nbones, _ = struct.unpack('>IHH', clump_pay[:8])
                parents = struct.unpack(f'>{nbones}h', clump_pay[8:8 + nbones * 2])

                cb_to_coord_idx = {}
                for i, (bname, _) in enumerate(coords):
                    parts = bname.lower().split(' ', 1)
                    suf = parts[1].strip() if len(parts) > 1 else bname.lower()
                    for cb, target_suf in CANONICAL_SUFFIX.items():
                        if suf == target_suf and cb not in cb_to_coord_idx:
                            cb_to_coord_idx[cb] = i
                if len(cb_to_coord_idx) < 19:
                    print(f'{cid}: bind pose incompleta ({len(cb_to_coord_idx)}/20) — SKIP')
                    continue
                bind_pos, bind_rot = evaluate_fk(coords, parents)
                foot_y_cm = min(nucc_vec_to_three(bind_pos[cb_to_coord_idx[16]])[1], nucc_vec_to_three(bind_pos[cb_to_coord_idx[19]])[1]) - 8.15
                head_y_cm = nucc_vec_to_three(bind_pos[cb_to_coord_idx[5]])[1] + 24.5
                raw_h_cm = max(120.0, head_y_cm - foot_y_cm)
                world_scale = round(DATABOOK_HEIGHTS_CM.get(cid, 155.0) * CM_TO_WORLD, 3) / raw_h_cm

                # ---- clips completos dos skl do REPO ----
                hero = anims.setdefault(cid, {})
                for clip_key, seg_specs in skills_def.items():
                    segs = []
                    total_nf = 0
                    for suffix, chunk_name in seg_specs:
                        r = load_anm_from_repo(cid, suffix, chunk_name)
                        if not r:
                            print(f'{cid}.{clip_key}: {chunk_name} ausente — mantem')
                            continue
                        nf, lp, r_trks, p_trks = r
                        if nf < 2 or len(r_trks) < 12:
                            print(f'{cid}.{clip_key}: {chunk_name} muito curto/sem tracks — pula')
                            continue
                        segs.append((nf, r_trks, p_trks))
                        total_nf += nf

                    if not segs or total_nf < 4:
                        print(f'{cid}.{clip_key}: nenhum segmento valido')
                        continue

                    baked = bake_fk_clip_to_threejs(
                        coords, parents, bind_pos, bind_rot, cb_to_coord_idx,
                        segs, world_scale, foot_y_cm, loop=False, max_frames=total_nf,
                    )
                    if not baked or baked.get('numFrames', 0) < 4:
                        continue
                    baked['fps'] = 60
                    baked['name'] = f'{cid}_{clip_key}_full'
                    baked['source'] = '+'.join(chunk_name for _, chunk_name in seg_specs)
                    hero[clip_key] = baked
                    print(f'{cid}.{clip_key} <- {baked["source"]}: {baked["numFrames"]} frames @60fps = {baked["numFrames"]/60:.2f}s')

    with _io.open(ANIM_JSON, 'w', encoding='utf-8') as f:
        json.dump(anims, f, separators=(',', ':'), allow_nan=False)
    n = sum(len(v) for v in anims.values())
    print(f'\nmerge OK: {len(anims)} herois, {n} clips -> {ANIM_JSON}')


if __name__ == '__main__':
    main()
