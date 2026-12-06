# vecvideo

Turn a transparent (RGBA) video — a cut-out character, a figure with the background removed — into a clean vector-traced look, frame by frame, with an optional uniform outline.

[日本語は下にあります](#日本語)

## What it does

1. Reads every frame of the input; identical frames are traced only once.
2. Upscales each frame (×3 by default), traces it to SVG with [vtracer](https://github.com/visioncortex/vtracer), and renders it back with resvg.
3. Adds a uniform outline around the figure (`--rim`, 0 = none), and optionally removes small dark dots the tracer leaves on flat areas (`--despeckle`).
4. Steadies the result: where the source did not change from the previous frame, the previous output is kept, so traced edges do not shimmer.
5. Writes a record of how the video was made, and a speck check listing frames worth a look.

Traced frames are cached by settings, so re-running after a small change only traces what changed. Changing any setting or the vtracer/resvg version uses a separate cache folder automatically.

## Requirements

- Python 3.10+ (tested on 3.14)
- ffmpeg and ffprobe on PATH
- `pip install -r requirements.txt`

Works with vtracer 0.6.x and 1.x (tested with 0.6.15 and 1.0.0: identical output on the same input).

## Usage

```
python vecvideo.py input.mkv output.mkv
python vecvideo.py input.mov output.webm --despeckle --rim 0
python vecvideo.py input.mkv output.mov --rim 8 --rim-color 255,255,255 -j 4
```

The input needs an alpha channel (for example FFV1 `.mkv` with `bgra`, ProRes 4444 `.mov`, or VP9 `.webm` with alpha). An input with no transparent pixels stops with a message; `--allow-opaque` traces the whole frame anyway.

| Option | Default | Meaning |
| --- | --- | --- |
| `-j`, `--jobs` | CPUs − 1 | parallel tracers |
| `--upscale` | 3 | trace scale; higher is smoother and slower |
| `--rim` | 5 | outline width in px, 0 = no outline |
| `--rim-color` | 250,247,241 | outline colour R,G,B |
| `--rim-shape` | round | `round`: grown with a round brush (even width, rounded corners); `square`: grown with a square brush (corners and hair tips turn boxy, diagonals about 1.4× thicker). The difference grows with the width and is clear from about 12 px |
| `--rim-soft` | 1.2 | how softly the figure's edge blends into the outline |
| `--despeckle` | off | remove small dark dots the tracer adds on flat areas |
| `--no-stabilize` | off | write the raw per-frame trace |
| `--no-check` | off | skip the speck check |
| `--cache DIR` | OUTPUT.cache | traced-frame cache; can be shared between runs |
| `--top` | 12 | frames shown in the check sheet |

## Output files

- `OUTPUT` — `.mkv` (FFV1, lossless), `.mov` (ProRes 4444) or `.webm` (VP9). Alpha is kept in all three.
- `OUTPUT.json` — settings, library versions (vtracer, resvg_py, numpy, pillow, ffmpeg), the script's hash, frame counts, cache hits and timings.
- `OUTPUT.check.csv` — per frame: number and position of specks.
- `OUTPUT.check.png` — the frames with the most specks, source and trace side by side, specks boxed in red.

The speck check finds one fault type: dark dots on areas that are flat in the source. It does not judge flicker or problems already present in the source. Turning the check on or off does not re-trace cached frames.

## Limitations

- Audio is not carried over (frames go through a raw video pipe). Add it back with ffmpeg if needed.
- Constant frame rate only: the output uses the input's `r_frame_rate`, so variable-frame-rate input is not kept in sync.
- A truncated input is read up to where it breaks. ffmpeg treats this as a warning, so vecvideo prints the warning and carries on with fewer frames.

## Speed

On a 780×1440 figure, one unique frame takes about 12 s of CPU time; with 4 jobs, 24 unique frames took about 70 s. Frames that repeat — held poses, loops — are free.

## License

MIT. Dependencies: vtracer (MIT), resvg_py (MIT), numpy (BSD-3-Clause and others), Pillow (MIT-CMU). ffmpeg is called as an external program.

---

## 日本語

背景を抜いた透明つきの動画（切り抜いたキャラクターなど）を、1コマずつベクターでなぞった見た目の動画にします。まわりに均一なふち（縁取り）を付けることもできます。

### していること

1. 入力のコマを全部読みます。同じ絵のコマは1回だけなぞります。
2. 1コマずつ拡大して（標準は3倍）vtracer で SVG になぞり、resvg で画像に戻します。
3. 絵のまわりに均一なふちを付けます（`--rim`、0 で付けない）。`--despeckle` を付けると、平らな所になぞりが付けた小さな黒い点を消します。
4. ちらつきを止めます。元の絵が前のコマから変わっていない所は、前のコマの結果をそのまま使います。
5. どの設定・どの版で作ったかの記録と、点が多いコマの一覧を書き出します。

なぞったコマは設定ごとに取っておくので、少し直してやり直したときは、変わったコマだけなぞります。設定や vtracer・resvg の版が変わったときは、自動で別のフォルダを使います。

### 必要なもの

- Python 3.10 以上（3.14 で確認）
- ffmpeg と ffprobe
- `pip install -r requirements.txt`

vtracer は 0.6 系と 1 系のどちらでも動きます（0.6.15 と 1.0.0 で、同じ入力から同じ結果になることを確認）。

### 使い方

```
python vecvideo.py 入力.mkv 出力.mkv
python vecvideo.py 入力.mov 出力.webm --despeckle --rim 0
```

入力には透明の情報（アルファ）が要ります（例: `bgra` の FFV1 `.mkv`、ProRes 4444 の `.mov`、アルファつき VP9 の `.webm`）。透明な所がない動画を渡すと、なぞる前に止まって知らせます（`--allow-opaque` を付けると全体をなぞります）。

| オプション | 標準 | 意味 |
| --- | --- | --- |
| `-j`, `--jobs` | CPU数 − 1 | 同時になぞる数 |
| `--upscale` | 3 | なぞる時の拡大率。大きいほどなめらかで、遅い |
| `--rim` | 5 | ふちの太さ（px）。0 で付けない |
| `--rim-color` | 250,247,241 | ふちの色（R,G,B） |
| `--rim-shape` | round | `round`: 丸い筆で広げる（太さが均一で、角が丸い）。`square`: 四角い筆で広げる（角や髪の先が角ばり、斜めは約1.4倍太い）。差は太いほど大きく、12前後からはっきり出る |
| `--rim-soft` | 1.2 | 絵のきわをふちになじませる強さ |
| `--despeckle` | なし | 平らな所になぞりが付けた小さな黒い点を消す |
| `--no-stabilize` | なし | ちらつき止めをせず、なぞったままを書き出す |
| `--no-check` | なし | 点の確認をしない |
| `--cache フォルダ` | 出力名.cache | なぞったコマの置き場所。別の実行と共有できる |
| `--top` | 12 | 確認用の画像に並べるコマの数 |

### 出力されるファイル

- `出力` — `.mkv`（FFV1、劣化なし）、`.mov`（ProRes 4444）、`.webm`（VP9）。どれも透明を保ちます。
- `出力.json` — 設定、ライブラリの版（vtracer、resvg_py、numpy、Pillow、ffmpeg）、スクリプトの印、コマ数、キャッシュの使用数、かかった時間。
- `出力.check.csv` — コマごとの点の数と位置。
- `出力.check.png` — 点の多いコマを、元となぞりを左右に並べて拡大したもの。点は赤い枠で囲みます。

### 速さ

780×1440 の絵で、違う絵のコマ1枚あたり CPU 時間で約12秒かかります（4並列で、24種類のコマに約70秒）。同じ絵が続くコマ（止まっている所、繰り返し）は時間がかかりません。

点の確認で拾えるのは、元の絵が平らな所になぞりが付けた黒い点だけです。ちらつきや、元の絵の時点である問題は拾えません。確認をする・しないを切り替えても、なぞり済みのコマはなぞり直しません。

### できないこと

- 音声は引き継ぎません（コマを生のまま受け渡すため）。必要なら ffmpeg で付け直してください。
- コマの速さは一定の動画だけに対応します。入力の `r_frame_rate` で書き出すので、速さが変わる動画（VFR）は音や他の素材とずれます。
- 途中で切れたファイルは、切れた所まで読みます。ffmpeg は警告として扱うので、vecvideo も警告を表示して、少ないコマ数のまま続けます。

### ライセンス

MIT です。使っているライブラリは vtracer（MIT）、resvg_py（MIT）、numpy（BSD-3-Clause ほか）、Pillow（MIT-CMU）です。ffmpeg は外部のプログラムとして呼び出します。
