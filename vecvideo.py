#!/usr/bin/env python3
"""vecvideo - turn a transparent (RGBA) video into a vector-traced look, frame by frame.

Each frame is upscaled, traced to SVG with vtracer, rendered back with resvg, given an optional uniform
outline ("rim"), then the result is steadied so unchanged areas do not flicker. Identical frames are traced
once, and traced frames are cached by settings so a re-run only traces what changed.

Usage:
  python vecvideo.py INPUT OUTPUT [options]      (INPUT must have an alpha channel: a cut-out figure)

Outputs next to OUTPUT:
  OUTPUT                 the result (.mkv = FFV1 lossless, .mov = ProRes 4444, .webm = VP9; all keep alpha)
  OUTPUT.json            route record: settings, library versions, script hash, counts, timings, check summary
  OUTPUT.check.csv/.png  speck check: dark dots the tracer added on flat areas (per frame / zoomed top frames)
"""
import argparse, csv, hashlib, inspect, io, json, os, shutil, subprocess, sys, tempfile, time
from multiprocessing import Pool

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

__version__ = '0.1.2'

# vtracer settings (positional for convert_image_to_svg_py):
# colormode, hierarchical, mode, filter_speckle, color_precision, layer_difference, corner_threshold,
# length_threshold, max_iterations, splice_threshold, path_precision
VT_ARGS = ('color', 'stacked', 'spline', 10, 8, 6, 135, 8.0, 10, 90, 3)
DS_FLAT, DS_DEV, DS_MAXPX, DS_WIN = 16, 20, 40, 3            # despeckle
SPECK_DARK, SPECK_POP = 20, 20                               # speck check (uses DS_FLAT, DS_MAXPX too)
ST_TH, ST_GROW, ST_FEATHER = 30, 8, 2.0                      # stabilize
DEFAULT_RIM_COLOR = (250, 247, 241)


# ---------------------------------------------------------------- small image helpers
def maxf(a, r): return np.asarray(Image.fromarray(a).filter(ImageFilter.MaxFilter(2 * r + 1)))
def minf(a, r): return np.asarray(Image.fromarray(a).filter(ImageFilter.MinFilter(2 * r + 1)))
def blur(a, s): return np.asarray(Image.fromarray(a).filter(ImageFilter.GaussianBlur(s)))


def components(mask):
    """8-connected components of a sparse mask, as (ys, xs, list of index lists)"""
    ys, xs = np.nonzero(mask)
    idx = {(int(y), int(x)): k for k, (y, x) in enumerate(zip(ys, xs))}
    seen = [False] * len(ys); comps = []
    for k in range(len(ys)):
        if seen[k]: continue
        seen[k] = True; st = [k]; mem = []
        while st:
            j = st.pop(); mem.append(j); y, x = int(ys[j]), int(xs[j])
            for dy in (-1, 0, 1):
                for dx in (-1, 0, 1):
                    q = idx.get((y + dy, x + dx))
                    if q is not None and not seen[q]: seen[q] = True; st.append(q)
        comps.append(mem)
    return ys, xs, comps


# ---------------------------------------------------------------- tracing
VT1_OPTIMIZE = 0   # vtracer 1.x only: 0 = no extra SVG optimisation (closest to 0.6.x output)


def vt1_config():
    cm, hier, mode, fs, cp, ld, ct, lt, mi, st, pp = VT_ARGS
    return dict(clustering={'color': 'color-cluster', 'binary': 'bw'}[cm], hierarchical=hier, mode=mode, filter_speckle=fs,
                color_precision=cp, layer_difference=ld, corner_threshold=ct, length_threshold=lt, max_iterations=mi,
                splice_threshold=st, path_precision=pp, optimize=VT1_OPTIMIZE)


def trace(a, tmp, up):
    import vtracer, resvg_py
    im = Image.fromarray(a, 'RGBA').resize((a.shape[1] * up, a.shape[0] * up), Image.LANCZOS)
    pin, pout = f'{tmp}.png', f'{tmp}.svg'; im.save(pin)
    if hasattr(vtracer, 'convert_image_to_svg_py'):   # vtracer 0.6.x: file in/out + positional args (works on Python 3.14)
        vtracer.convert_image_to_svg_py(pin, pout, *VT_ARGS)
    else:                                             # vtracer 1.x: Config object, same settings
        vtracer.Config(**vt1_config()).convert_file(pin, pout)
    h, w = a.shape[:2]
    svg = open(pout).read().replace(f'width="{im.width}" height="{im.height}"',
                                    f'width="{w}" height="{h}" viewBox="0 0 {im.width} {im.height}"', 1)
    os.remove(pin); os.remove(pout)
    return np.asarray(Image.open(io.BytesIO(bytes(resvg_py.svg_to_bytes(svg_string=svg)))).convert('RGBA')).copy()


def trace_clean(raw, tmp, up):
    """drop the half-transparent fringe (alpha < 128) before tracing, and keep the trace inside the original shape"""
    r = raw.copy(); m = r[..., 3] >= 128; r[~m] = 0; r[m, 3] = 255
    t = trace(r, tmp, up)
    shape = blur(m.astype(np.uint8) * 255, 0.6).astype(np.float32)
    t[..., 3] = np.minimum(t[..., 3].astype(np.float32), shape).astype(np.uint8)
    return t


def dilate_round(m, r):
    """grow a 0/255 mask by r px with a round brush (MaxFilter grows with a square one)"""
    h, w = m.shape; pad = np.pad(m, r); out = np.zeros_like(m)
    for dy in range(-r, r + 1):
        for dx in range(-r, r + 1):
            if dy * dy + dx * dx <= r * (r + 1):
                np.maximum(out, pad[r + dy:r + dy + h, r + dx:r + dx + w], out=out)
    return out


def rimmed(a, width, soft, color, shape='round'):
    """uniform outline of `width` px around the figure; the figure's edge blends into it.
    shape: 'square' grows the outline with a square brush (corners stick out), 'round' with a round one"""
    al = a[..., 3]
    solid = (al > 128).astype(np.uint8) * 255
    grown = dilate_round(solid, width) if shape == 'round' else maxf(solid, width)
    rim_a = blur(grown, 0.8).astype(np.float32) / 255
    core = minf(solid, 1)
    fa = np.maximum(blur(core, soft).astype(np.float32) / 255, (minf(solid, 2) > 0).astype(np.float32)) * (al.astype(np.float32) / 255)
    rgb = a[..., :3].astype(np.float32)
    o_rgb = rgb * fa[..., None] + np.array(color, np.float32) * (1 - fa[..., None])
    o_a = np.maximum(fa, rim_a)
    return np.dstack([o_rgb, o_a * 255]).clip(0, 255).astype(np.uint8)


def despeckle(raw, tr):
    """recolour small blobs the tracer added where the source is flat, with the median of the surrounding trace"""
    valid = (raw[..., 3] > 250) & (tr[..., 3] > 250)
    if not valid.any(): return tr, 0
    E = np.abs(tr[..., :3].astype(np.int16) - raw[..., :3].astype(np.int16)).max(-1)
    L = np.round(raw[..., :3].astype(np.float32).mean(-1)).astype(np.uint8)
    rng = maxf(L, 1).astype(np.int16) - minf(L, 1).astype(np.int16)
    cand = valid & (rng < DS_FLAT) & (E > DS_DEV)
    if not cand.any(): return tr, 0
    ys, xs, comps = components(cand)
    out = tr.copy(); h, w = cand.shape; fixed = 0
    for mem in comps:
        if len(mem) > DS_MAXPX: continue
        for j in mem:
            y, x = int(ys[j]), int(xs[j])
            y0, y1, x0, x1 = max(0, y - DS_WIN), min(h, y + DS_WIN + 1), max(0, x - DS_WIN), min(w, x + DS_WIN + 1)
            ok = valid[y0:y1, x0:x1] & ~cand[y0:y1, x0:x1]
            if ok.sum() < 8: continue
            out[y, x, :3] = np.median(tr[y0:y1, x0:x1, :3][ok], axis=0).astype(np.uint8)
            fixed += 1
    return out, fixed


def specks(raw, vec):
    """centres of dark dots in `vec` on areas where `raw` is flat (the tracer's typical fault)"""
    valid = (raw[..., 3] > 250) & (vec[..., 3] > 250)
    if not valid.any(): return []
    L = np.round(raw[..., :3].astype(np.float32).mean(-1)).astype(np.uint8)
    Lv = np.round(vec[..., :3].astype(np.float32).mean(-1)).astype(np.uint8)
    flat = (maxf(L, 1).astype(np.int16) - minf(L, 1).astype(np.int16)) < DS_FLAT
    med = np.asarray(Image.fromarray(Lv).filter(ImageFilter.MedianFilter(7))).astype(np.int16)
    dark = (L.astype(np.int16) - Lv.astype(np.int16) > SPECK_DARK) & (med - Lv.astype(np.int16) > SPECK_POP)
    mask = valid & flat & dark
    if not mask.any(): return []
    ys, xs, comps = components(mask)
    return [(int(ys[m].mean()), int(xs[m].mean())) for m in comps if len(m) <= DS_MAXPX]


def read_meta(out):
    """cached result of one frame: {'specks': list or None (not checked), 'fixed': int}, or None when not traced yet"""
    meta = out + '.json'
    if not (os.path.exists(out) and os.path.exists(meta)): return None
    try:
        with open(meta) as f: return json.load(f)
    except (OSError, ValueError):
        return None


def write_meta(out, m):
    tmp = out + f'.json.{os.getpid()}.tmp'
    with open(tmp, 'w') as f: json.dump(m, f)
    os.replace(tmp, out + '.json')


def work(task):
    """trace one unique frame, or only run the speck check on a cached trace; returns key, specks, despeckled px, traced?"""
    key, inp, out, tmpd, cfg = task
    raw = np.load(inp); os.remove(inp)
    m = read_meta(out)
    if m is not None:   # traced before without the check
        res = np.asarray(Image.open(out).convert('RGBA'))
        m['specks'] = specks(raw, res); write_meta(out, m)
        return key, m['specks'], m['fixed'], False
    if raw[..., 3].max() == 0: res, fixed = raw, 0
    else:
        res = trace_clean(raw, f'{tmpd}/{key}', cfg['upscale'])
        if cfg['rim'] > 0: res = rimmed(res, cfg['rim'], cfg['rim_soft'], cfg['rim_color'], cfg['rim_shape'])
        fixed = 0
        if cfg['despeckle']: res, fixed = despeckle(raw, res)
    sp = specks(raw, res) if cfg['check'] else None
    tmp = out + f'.{os.getpid()}.tmp.png'
    Image.fromarray(res, 'RGBA').save(tmp, compress_level=1); os.replace(tmp, out)
    write_meta(out, dict(specks=sp, fixed=fixed))
    return key, sp, fixed, True


# ---------------------------------------------------------------- video io
def probe(path):
    s = json.loads(subprocess.check_output(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries',
                                            'stream=width,height,r_frame_rate,pix_fmt', '-of', 'json', path]))['streams'][0]
    return s['width'], s['height'], s['r_frame_rate'], s.get('pix_fmt', '')


_warned = set()


def read_frames(path, w, h):
    """raw RGBA frames. Raises if ffmpeg fails; prints ffmpeg's warnings once (a truncated file only warns,
    e.g. 'File ended prematurely', and ffmpeg still exits 0 with fewer frames)"""
    p = subprocess.Popen(['ffmpeg', '-v', 'warning', '-i', path, '-f', 'rawvideo', '-pix_fmt', 'rgba', '-'],
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    n = w * h * 4
    try:
        while True:
            b = p.stdout.read(n)
            if len(b) < n: break
            yield b
        err = p.stderr.read().decode(errors='replace').strip()
        if p.wait() != 0 or len(b):
            raise RuntimeError(f'ffmpeg could not read all of {path}' + (f': {err.splitlines()[-1]}' if err else ''))
        if err and path not in _warned:
            _warned.add(path)
            print(f'warning: ffmpeg reported problems reading {path} (the output may be shorter than expected):\n  '
                  + '\n  '.join(err.splitlines()[-5:]), file=sys.stderr, flush=True)
    finally:
        if p.poll() is None: p.kill(); p.wait()


def encoder(path, w, h, fps):
    ext = os.path.splitext(path)[1].lower()
    codec = {'.mkv': ['-c:v', 'ffv1', '-level', '3', '-slices', '16', '-pix_fmt', 'bgra'],   # level 3 + slices: encodes in parallel, still lossless
             '.mov': ['-c:v', 'prores_ks', '-profile:v', '4444', '-pix_fmt', 'yuva444p10le'],
             '.webm': ['-c:v', 'libvpx-vp9', '-pix_fmt', 'yuva420p', '-b:v', '0', '-crf', '20']}.get(ext)
    if codec is None: sys.exit(f'output must be .mkv, .mov or .webm (got {ext or "no extension"})')
    tmp = path + '.tmp' + ext
    p = subprocess.Popen(['ffmpeg', '-v', 'error', '-y', '-f', 'rawvideo', '-pix_fmt', 'rgba', '-s', f'{w}x{h}', '-r', fps,
                          '-i', '-'] + codec + [tmp], stdin=subprocess.PIPE)
    return p, tmp


def stabilize(raws, vecs, write, h, w, rim=0, shape='round'):
    """re-use the previous output where the source did not change, so the trace does not shimmer.
    The re-drawn area reaches past the change by at least the outline width, or the old outline stays behind as streaks"""
    reach = rim * (1.42 if shape == 'square' else 1.0)   # a square brush reaches ~1.4x further on diagonals
    grow = max(ST_GROW, 4 * int(np.ceil((reach + 0.5) / 4)))   # the mask is grown at 1/4 scale, so in steps of 4 px
    prev_r = prev_o = ref = None
    for br, v in zip(raws, vecs):
        r = np.frombuffer(br, np.uint8).reshape(h, w, 4)
        if prev_r is None:
            o = v.astype(np.float32); ref = r.copy()
        elif np.array_equal(r, prev_r):
            o = prev_o
        else:
            ch = np.abs(r.astype(np.int16) - ref.astype(np.int16)).max(-1) > ST_TH
            ys, xs = np.nonzero(ch)
            o = prev_o.copy()
            if len(ys):
                y0, y1 = max(0, ys.min() - grow - 8), min(h, ys.max() + grow + 9)
                x0, x1 = max(0, xs.min() - grow - 8), min(w, xs.max() + grow + 9)
                sub = Image.fromarray(ch[y0:y1, x0:x1].astype(np.uint8) * 255)
                sw, sh = max(1, (x1 - x0) // 4), max(1, (y1 - y0) // 4)
                sm = sub.resize((sw, sh), Image.BOX).point(lambda p: 255 if p > 40 else 0)
                sm = sm.filter(ImageFilter.MaxFilter(2 * (grow // 4) + 1)).resize((x1 - x0, y1 - y0), Image.BILINEAR)
                sm = sm.filter(ImageFilter.GaussianBlur(ST_FEATHER))
                m = (np.asarray(sm).astype(np.float32) / 255)[..., None]
                o[y0:y1, x0:x1] = prev_o[y0:y1, x0:x1] * (1 - m) + v[y0:y1, x0:x1].astype(np.float32) * m
                upd = m[..., 0] > 0.5
                ref = ref.copy(); ref[y0:y1, x0:x1][upd] = r[y0:y1, x0:x1][upd]
        write(o.clip(0, 255).astype(np.uint8).tobytes())
        prev_r, prev_o = r, o


# ---------------------------------------------------------------- route record
def lib_versions():
    import importlib.metadata as md
    out = {}
    for p in ('vtracer', 'resvg_py', 'numpy', 'pillow'):
        try: out[p] = md.version(p)
        except md.PackageNotFoundError: out[p] = None
    out['ffmpeg'] = subprocess.run(['ffmpeg', '-version'], capture_output=True, text=True).stdout.split('\n')[0]
    return out


def settings_key(cfg, libs):
    """cache folder name: changes whenever anything that changes a traced frame changes"""
    src = ''.join(inspect.getsource(f) for f in (trace, trace_clean, rimmed, despeckle, specks))
    src += repr((VT_ARGS, VT1_OPTIMIZE, DS_FLAT, DS_DEV, DS_MAXPX, DS_WIN, SPECK_DARK, SPECK_POP))
    src += json.dumps({k: cfg[k] for k in ('upscale', 'rim', 'rim_soft', 'rim_color', 'rim_shape', 'despeckle')}, sort_keys=True)
    src += json.dumps({k: libs[k] for k in ('vtracer', 'resvg_py')}, sort_keys=True)
    return hashlib.sha1(src.encode()).hexdigest()[:12]


# ---------------------------------------------------------------- check sheet
def check_sheet(path, src, w, h, keyof, cache_dir, picked):
    want = {r['frame']: r for r in picked}; tiles = []
    S = 120
    for k, br in enumerate(read_frames(src, w, h)):
        if k not in want: continue
        r = want[k]; cy, cx = r['speck_at'][0]
        y0, x0 = max(0, min(h - 2 * S, cy - S)), max(0, min(w - 2 * S, cx - S))
        def crop(im):
            bg = Image.new('RGB', (w, h), (128, 128, 128)); bg.paste(im, (0, 0), im)
            return bg.crop((x0, y0, x0 + 2 * S, y0 + 2 * S)).resize((4 * S, 4 * S), Image.NEAREST)
        t = Image.new('RGB', (8 * S + 10, 4 * S + 26), (255, 255, 255))
        t.paste(crop(Image.frombytes('RGBA', (w, h), br)), (0, 26))
        t.paste(crop(Image.open(f'{cache_dir}/{keyof[k]}.png').convert('RGBA')), (4 * S + 10, 26))
        d = ImageDraw.Draw(t); d.text((4, 6), f"frame {k}  {r['sec']}s  specks {r['speck']}   (left: source, right: trace)", fill=(0, 0, 0))
        for yy, xx in r['speck_at']:
            if y0 <= yy < y0 + 2 * S and x0 <= xx < x0 + 2 * S:
                px, py = (xx - x0) * 2 + 4 * S + 10, (yy - y0) * 2 + 26
                d.rectangle((px - 12, py - 12, px + 12, py + 12), outline=(255, 0, 0), width=2)
        tiles.append(t)
        if len(tiles) == len(want): break
    if not tiles: return
    cols = 2 if len(tiles) > 1 else 1; rws = (len(tiles) + cols - 1) // cols
    sheet = Image.new('RGB', (cols * tiles[0].width, rws * tiles[0].height), (255, 255, 255))
    for i, t in enumerate(tiles): sheet.paste(t, ((i % cols) * t.width, (i // cols) * t.height))
    sheet.save(path)


# ---------------------------------------------------------------- main
def parse_color(s):
    try:
        c = tuple(int(v) for v in s.split(','))
        assert len(c) == 3 and all(0 <= v <= 255 for v in c)
        return c
    except Exception:
        raise argparse.ArgumentTypeError('colour must be R,G,B with values 0-255, e.g. 250,247,241')


def main(argv=None):
    ap = argparse.ArgumentParser(description='Vector-trace a transparent (RGBA) video frame by frame.')
    ap.add_argument('input', help='video with an alpha channel (e.g. a cut-out figure as .mkv/.mov/.webm)')
    ap.add_argument('output', help='.mkv (FFV1, lossless), .mov (ProRes 4444) or .webm (VP9); alpha is kept')
    ap.add_argument('-j', '--jobs', type=int, default=max(1, (os.cpu_count() or 2) - 1), help='parallel tracers (default: CPUs - 1)')
    ap.add_argument('--upscale', type=int, default=3, help='trace at this scale; higher = smoother curves, slower (default 3)')
    ap.add_argument('--rim', type=int, default=5, help='outline width in px; 0 = no outline (default 5)')
    ap.add_argument('--rim-color', type=parse_color, default=DEFAULT_RIM_COLOR, help='outline colour R,G,B (default 250,247,241)')
    ap.add_argument('--rim-shape', choices=('square', 'round'), default='round',
                    help='round: outline grown with a round brush (even width); square: with a square brush, boxy corners (default round)')
    ap.add_argument('--rim-soft', type=float, default=1.2, help='softness of the figure edge into the outline (default 1.2)')
    ap.add_argument('--despeckle', action='store_true', help='remove small dark dots the tracer adds on flat areas')
    ap.add_argument('--no-stabilize', action='store_true', help='write the raw per-frame trace (may shimmer)')
    ap.add_argument('--no-check', action='store_true', help='skip the speck check')
    ap.add_argument('--cache', help='folder for traced frames, shareable between runs (default: OUTPUT.cache)')
    ap.add_argument('--top', type=int, default=12, help='frames shown in the check sheet (default 12)')
    ap.add_argument('--allow-opaque', action='store_true', help='run even if the input seems to have no transparency')
    ap.add_argument('--version', action='version', version=f'vecvideo {__version__}')
    a = ap.parse_args(argv)
    if a.upscale < 1 or a.rim < 0 or a.jobs < 1: ap.error('--upscale and --jobs must be >= 1, --rim >= 0')
    if os.path.splitext(a.output)[1].lower() not in ('.mkv', '.mov', '.webm'): ap.error('OUTPUT must end in .mkv, .mov or .webm')
    for tool in ('ffmpeg', 'ffprobe'):
        if not shutil.which(tool): sys.exit(f'{tool} not found on PATH')

    T0 = time.time()
    w, h, fps, pix_fmt = probe(a.input)
    num, den = map(int, fps.split('/')); fps_f = num / den
    cfg = dict(upscale=a.upscale, rim=a.rim, rim_soft=a.rim_soft, rim_color=list(a.rim_color), rim_shape=a.rim_shape,
               despeckle=a.despeckle, check=not a.no_check)
    libs = lib_versions()
    skey = settings_key(cfg, libs)
    cache_root = os.path.abspath(a.cache or a.output + '.cache')
    cache_dir = os.path.join(cache_root, skey); os.makedirs(cache_dir, exist_ok=True)
    with open(os.path.join(cache_dir, 'settings.json'), 'w') as f:
        json.dump(dict(settings={k: v for k, v in cfg.items() if k != 'check'}, libs=libs, vtracer_args=VT_ARGS, tool=__version__), f, indent=1)
    tmpd = tempfile.mkdtemp(prefix='vecvideo-'); tmp_out = None
    try:
        # 1) read: one task per unique frame that is not in the cache yet (or lacks the speck check)
        keyof, tasks, res, fixed_of, has_alpha = [], {}, {}, {}, False
        for b in read_frames(a.input, w, h):
            key = hashlib.sha1(b).hexdigest(); keyof.append(key)
            if key in tasks or key in res: continue
            arr = np.frombuffer(b, np.uint8).reshape(h, w, 4)
            has_alpha = has_alpha or bool((arr[..., 3] < 255).any())
            out = os.path.join(cache_dir, key + '.png')
            m = read_meta(out)
            if m is not None and (not cfg['check'] or m['specks'] is not None):
                res[key] = [tuple(p) for p in m['specks']] if m['specks'] is not None else []; fixed_of[key] = m['fixed']
                continue
            inp = os.path.join(tmpd, key + '.npy'); np.save(inp, arr)
            tasks[key] = (key, inp, out, tmpd, cfg)
        if not keyof: sys.exit(f'no frames read from {a.input}')
        if not has_alpha and not a.allow_opaque:
            sys.exit(f'{a.input} has no transparent pixels (pix_fmt {pix_fmt}). vecvideo traces cut-out figures: '
                     'remove the background first, or pass --allow-opaque to trace the whole frame anyway.')
        unique = len(tasks) + len(res)
        T1 = time.time()
        print(f'{len(keyof)} frames, {unique} unique, {len(res)} from cache', flush=True)

        # 2) trace
        traced = 0
        if tasks:
            with Pool(min(a.jobs, len(tasks))) as pool:
                for i, (key, sp, fixed, did) in enumerate(pool.imap_unordered(work, list(tasks.values()), chunksize=1)):
                    res[key] = [tuple(p) for p in sp] if sp is not None else []; fixed_of[key] = fixed; traced += did
                    if (i + 1) % 50 == 0 or i + 1 == len(tasks): print(f'traced {i + 1}/{len(tasks)}', flush=True)
        fixed_total = sum(fixed_of.values())
        T2 = time.time()

        # 3) write (stabilized unless --no-stabilize); a frame that repeats the previous one is not decoded again
        enc, tmp_out = encoder(a.output, w, h, fps)
        def vecs():
            last = cur = None
            for k in keyof:
                if k != last: cur = np.asarray(Image.open(os.path.join(cache_dir, k + '.png')).convert('RGBA')); last = k
                yield cur
        try:
            if a.no_stabilize:
                for v in vecs(): enc.stdin.write(v.tobytes())
            else:
                stabilize(read_frames(a.input, w, h), vecs(), enc.stdin.write, h, w, cfg['rim'], cfg['rim_shape'])
        finally:
            enc.stdin.close()
            rc = enc.wait()
        if rc != 0: sys.exit('ffmpeg failed to write ' + a.output)
        os.replace(tmp_out, a.output); tmp_out = None
        T3 = time.time()
    finally:
        shutil.rmtree(tmpd, ignore_errors=True)
        if tmp_out and os.path.exists(tmp_out): os.remove(tmp_out)

    # 4) check
    check = None
    if cfg['check']:
        rows = [dict(frame=k, sec=round(k / fps_f, 2), speck=len(res[key]), speck_at=res[key][:8]) for k, key in enumerate(keyof)]
        with open(a.output + '.check.csv', 'w', newline='') as f:
            wr = csv.writer(f); wr.writerow(['frame', 'sec', 'speck', 'speck_at(y,x)'])
            for r in rows: wr.writerow([r['frame'], r['sec'], r['speck'], r['speck_at']])
        picked, seen = [], set()
        for r in sorted(rows, key=lambda r: (-r['speck'], r['frame'])):
            sig = tuple(r['speck_at'])
            if r['speck'] and sig not in seen: picked.append(r); seen.add(sig)
            if len(picked) >= a.top: break
        check = dict(frames_with_speck=sum(1 for r in rows if r['speck']), max_speck=max(r['speck'] for r in rows),
                     top=sorted(picked, key=lambda r: r['frame']))
        if picked: check_sheet(a.output + '.check.png', a.input, w, h, keyof, cache_dir, picked)
        elif os.path.exists(a.output + '.check.png'): os.remove(a.output + '.check.png')
    T4 = time.time()

    me = os.path.abspath(__file__)
    with open(me, 'rb') as f: me_sha = hashlib.sha1(f.read()).hexdigest()[:12]
    record = dict(tool=dict(name='vecvideo', version=__version__, sha1=me_sha),
                  input=os.path.abspath(a.input), output=os.path.abspath(a.output), size=[w, h], fps=fps,
                  settings=dict(cfg, stabilize=not a.no_stabilize, vtracer_args=list(VT_ARGS)), libs=libs,
                  cache=dict(dir=cache_dir, key=skey), frames=len(keyof), unique=unique, traced_now=traced,
                  from_cache=unique - traced, despeckled_px=fixed_total,
                  seconds=dict(read=round(T1 - T0, 1), trace=round(T2 - T1, 1), write=round(T3 - T2, 1),
                               check=round(T4 - T3, 1), total=round(T4 - T0, 1)),
                  check=check)
    with open(a.output + '.json', 'w') as f: json.dump(record, f, indent=1, ensure_ascii=False)
    print(f'wrote {a.output}  ({len(keyof)} frames, traced {traced}, from cache {unique - traced}, {T4 - T0:.0f} s)', flush=True)
    if check is not None:
        print(f"speck check: {check['frames_with_speck']} frames with specks, max {check['max_speck']}"
              + (f" -> see {a.output}.check.png (try --despeckle)" if check['frames_with_speck'] else ''), flush=True)


if __name__ == '__main__':
    main()
