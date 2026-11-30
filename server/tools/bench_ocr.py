"""Benchmark OCR engines over pages, with optional golden-label scoring.

Run from `server/` so `.env` and the CWD-relative model caches behave like the
server does:

    .venv\\Scripts\\python.exe -m tools.bench_ocr ..\\mangaPanelForTesting.jpg

Every page is read the way one request would read it: the same ComicDetector
picks the boxes, then each box goes through `read_crop()` -- padding and the
dark-bubble invert retry included. Model loading is reported separately, since
the server pays it once per process.

Golden labels live in a JSONL file, one row per box:

    {"page": "naver-105-1.jpg", "index": 3, "text": "안녕하세요"}

`--dump-crops DIR` writes every padded crop exactly as an engine sees it, plus
a per-page manifest carrying a sha256 for each crop. A scoring run rewrites the
same files and reports labels whose sha256 no longer matches, so a label file
can never silently score a different crop than the one it was written for.
"""

import argparse
import hashlib
import io
import json
import re
import sys
import time
import unicodedata
from pathlib import Path

# `python tools/bench_ocr.py` puts tools/ on sys.path, not the package root.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PIL import Image  # noqa: E402

from mt.detector import ComicDetector  # noqa: E402
from mt.geometry import sort_reading_order  # noqa: E402
from mt.ocr import get_engine, padded_crop, read_crop  # noqa: E402
from mt.pipeline import TEXT_KINDS  # noqa: E402
from mt.schemas import Box  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PAGE = REPO_ROOT / "mangaPanelForTesting.jpg"
DEFAULT_ENGINES = ["manga_ocr", "paddle:v5", "ppocrv6:manga"]

# One box read: (text, confidence, seconds, golden label or None)
Read = tuple[str, float | None, float, str | None]


class Report:
    """Prints every line and keeps them, so `--out` always gets the full UTF-8 report."""

    def __init__(self, path: str | None):
        self.path = Path(path) if path else None
        self.lines: list[str] = []

    def __call__(self, text: str = "") -> None:
        self.lines.append(text)
        try:
            print(text)
        except OSError:
            # A closed pipe (piping the run through a filter) must not abort the
            # run: the report file is what the result is read from.
            pass

    def save(self) -> None:
        if self.path:
            self.path.write_text("\n".join(self.lines) + "\n", encoding="utf-8")
            print(f"report written to {self.path}")


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("images", nargs="*", default=[str(DEFAULT_PAGE)])
    p.add_argument(
        "--engines", nargs="+", default=DEFAULT_ENGINES, help="engine keys to run"
    )
    p.add_argument("--lang", default="ja", help="source language (decides reading order)")
    p.add_argument("--limit", type=int, default=0, help="only the first N boxes per page")
    p.add_argument("--dump-crops", help="write crops + sha256 manifests under this dir")
    p.add_argument("--gt", help="golden-label JSONL to score against")
    p.add_argument(
        "--detect-only",
        action="store_true",
        help="just find boxes (and dump crops); loads no OCR engine",
    )
    p.add_argument("--out", help="write the full report to this UTF-8 file")
    return p.parse_args()


def edit_distance(ref: list | str, hyp: list | str) -> int:
    """Levenshtein distance, two rolling rows so long lines stay cheap."""
    prev = list(range(len(hyp) + 1))
    for i, r in enumerate(ref, start=1):
        cur = [i]
        for j, h in enumerate(hyp, start=1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (r != h)))
        prev = cur
    return prev[-1]


def normalize(text: str) -> str:
    """Fold typography before scoring: NFKC (full-width -> ASCII) plus the
    variants engines disagree on without being wrong, so CER measures
    recognition rather than punctuation style. Runs of dots and dashes collapse
    to one, so a letterer's "……" and an engine's "..." both count as one
    ellipsis instead of a three-character mismatch. `ー` (prolonged sound mark)
    must never be touched."""
    text = unicodedata.normalize("NFKC", text)
    for variant in ("〜", "～"):
        text = text.replace(variant, "~")
    for variant in ("…", "⋯"):
        text = text.replace(variant, ".")
    for variant in ("―", "—", "−", "‐", "‑"):
        text = text.replace(variant, "-")
    text = re.sub(r"\.{2,}", ".", text)
    return re.sub(r"-{2,}", "-", text)


def load_gt(path: Path) -> dict[tuple[str, int], str]:
    """Labels from one JSONL file, or from every *.jsonl in a directory."""
    files = sorted(path.glob("*.jsonl")) if path.is_dir() else [path]
    labels: dict[tuple[str, int], str] = {}
    for file in files:
        for line in file.read_text(encoding="utf-8").splitlines():
            if line.strip():
                row = json.loads(line)
                labels[(row["page"], int(row["index"]))] = row["text"]
    return labels


def page_boxes(
    detector: ComicDetector, page: Image.Image, lang: str, limit: int
) -> list[tuple[Box, str, float]]:
    found = detector.detect(page)
    texts = [(b, k, s) for b, k, s in found if k in TEXT_KINDS]
    order = sort_reading_order([b for b, _, _ in texts], rtl=lang == "ja")
    boxes = [texts[i] for i in order]
    return boxes[:limit] if limit else boxes


def dump_crop(crops_dir: Path, page_name: str, index: int, crop: Image.Image) -> dict:
    """Write the crop PNG and return its manifest row (sha256 over the PNG bytes)."""
    buf = io.BytesIO()
    crop.save(buf, format="PNG")
    data = buf.getvalue()
    path = crops_dir / f"{Path(page_name).stem}-b{index:02d}.png"
    path.write_bytes(data)
    return {
        "index": index,
        "crop": path.name,
        "size": [crop.width, crop.height],
        "sha256": hashlib.sha256(data).hexdigest(),
    }


def read_manifest(path: Path) -> dict[int, str]:
    """index -> sha256 from a previous dump, or {} when there is none."""
    if not path.exists():
        return {}
    rows = [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    return {int(r["index"]): r["sha256"] for r in rows}


def summarize(rows: list[Read]) -> dict:
    """One engine's numbers over one set of boxes.

    CER is corpus level (total character errors / total reference characters),
    which stays comparable across corpora of different sizes, and `err` is the
    absolute number of character errors -- one or two of them is noise from a
    single misread glyph, not a ranking. Boxes whose label is empty hold no text
    at all, so they are scored as `noise` (text invented) instead of CER.
    """
    scored = [r for r in rows if r[3]]
    refs = ["".join(normalize(r[3]).split()) for r in scored]
    hyps = ["".join(normalize(r[0]).split()) for r in scored]
    errors = [edit_distance(a, b) for a, b in zip(refs, hyps)]
    words = [(normalize(r[3]).split(), normalize(r[0]).split()) for r in scored]
    wers = [edit_distance(a, b) for a, b in words if a]
    confs = [c for _, c, _, _ in rows if c is not None]
    total = sum(s for _, _, s, _ in rows)
    return {
        "chars": sum(len(t) for t, _, _, _ in rows),
        "empty": sum(1 for t, _, _, _ in rows if not t),
        "conf": sum(confs) / len(confs) if confs else None,
        "total": total,
        "per_box": total / len(rows) if rows else 0.0,
        "cer": sum(errors) / sum(len(a) for a in refs) if refs else None,
        "err": sum(errors),
        "wer": sum(wers) / sum(len(a) for a, _ in words if a) if wers else None,
        "labels": len(scored),
        "noise": sum(1 for t, _, _, ref in rows if ref == "" and t),
    }


def table(report: Report, engines: list[str], stats: dict[str, dict], scored: bool) -> None:
    width = max(len(k) for k in engines) + 2
    head = f"{'engine':<{width}}{'chars':>7}{'empty':>7}{'conf':>7}{'total s':>9}{'s/box':>8}{'load s':>8}"
    if scored:
        head += f"{'CER':>8}{'err':>6}{'WER':>8}{'labels':>8}{'noise':>7}"
    report(head)
    for key in engines:
        s = stats[key]
        conf = f"{s['conf']:.3f}" if s["conf"] is not None else "-"
        load = f"{s['load']:.1f}" if "load" in s else "-"
        row = (
            f"{key:<{width}}{s['chars']:>7}{s['empty']:>7}{conf:>7}"
            f"{s['total']:>9.2f}{s['per_box']:>8.2f}{load:>8}"
        )
        if scored:
            cer_text = f"{s['cer']:.4f}" if s["cer"] is not None else "-"
            wer_text = f"{s['wer']:.4f}" if s["wer"] is not None else "-"
            row += f"{cer_text:>8}{s['err']:>6}{wer_text:>8}{s['labels']:>8}{s['noise']:>7}"
        report(row)


def main() -> None:
    args = parse_args()
    # The Windows console defaults to cp1252 and raises on kana; UTF-8 plus
    # `--out` (which always writes UTF-8) keeps the text readable either way.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    show = Report(args.out)
    labels = load_gt(Path(args.gt)) if args.gt else {}
    crops_dir = Path(args.dump_crops) if args.dump_crops else None
    if crops_dir:
        crops_dir.mkdir(parents=True, exist_ok=True)
    if args.detect_only:
        args.engines = []

    detector = ComicDetector()
    loaded: dict[str, float] = {}
    for key in args.engines:
        t0 = time.perf_counter()
        get_engine(key)
        loaded[key] = time.perf_counter() - t0

    overall: dict[str, list[Read]] = {key: [] for key in args.engines}
    for image_arg in args.images:
        image_path = Path(image_arg)
        page = Image.open(image_path).convert("RGB")
        boxes = page_boxes(detector, page, args.lang, args.limit)
        show(f"\n=== page {image_path.name} ({page.width}x{page.height}), lang={args.lang}")
        show(f"boxes  {len(boxes)}")
        if not boxes:
            continue

        manifest = read_manifest(crops_dir / f"{image_path.stem}.jsonl") if crops_dir else {}
        rows: list[dict] = []
        stale = 0
        page_reads: dict[str, list[Read]] = {key: [] for key in args.engines}
        for i, (box, kind, det) in enumerate(boxes, start=1):
            row = {"index": i, "kind": kind, "det": round(det, 3), "box": box.model_dump()}
            if crops_dir:
                row.update(dump_crop(crops_dir, image_path.name, i, padded_crop(page, box)))
                if i in manifest and manifest[i] != row["sha256"]:
                    stale += 1
            rows.append(row)
            show(f"\n--- {image_path.name} box {i} {kind} det={det:.2f} {box.w}x{box.h} @({box.x},{box.y})")
            label = labels.get((image_path.name, i))
            if label is not None:
                show(f"{'GT':<14} {label!r}")
            for key in args.engines:
                t1 = time.perf_counter()
                res = read_crop(get_engine(key), page, box)
                secs = time.perf_counter() - t1
                read = (res.text.strip(), res.confidence, secs, label)
                page_reads[key].append(read)
                overall[key].append(read)
                shown = "-" if res.confidence is None else f"{res.confidence:.2f}"
                show(f"{key:<14} {secs:5.2f}s conf={shown:<5} {read[0]!r}")
            row["reads"] = {key: {"text": page_reads[key][-1][0]} for key in args.engines}

        if crops_dir:
            path = crops_dir / f"{image_path.stem}.jsonl"
            path.write_text(
                "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
                encoding="utf-8",
            )
            note = f" ({stale} labels written for other crops)" if stale else ""
            show(f"\ncrops  {len(rows)} -> {path}{note}")
        if labels:
            known = sum(1 for r in page_reads[args.engines[0]] if r[3] is not None)
            show(f"labels {known}/{len(boxes)} boxes of this page")
        if args.engines:
            show()
            table(show, args.engines, {k: summarize(v) for k, v in page_reads.items()}, bool(labels))

    if len(args.images) > 1 and args.engines:
        show(f"\n=== all pages, lang={args.lang}")
        table(show, args.engines, {k: summarize(v) for k, v in overall.items()}, bool(labels))
    show.save()


if __name__ == "__main__":
    main()
