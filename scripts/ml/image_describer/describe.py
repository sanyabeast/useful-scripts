"""Describe images with Florence-2 on the CPU, in batches, for text-only LLM agents.

Made for weak local models (e.g. OpenCode with an Ollama model) that cannot see images: a subagent
runs this script and reads the descriptions. The model loads once per run (10-15 s), so give it
all images in one call and let one run do both the overview and the details.

Modes (--mode):
  scan    short caption + text found on the image (OCR), ~5 s per image on the CPU. Default.
  detail  detailed description (fast search), ~8 s per image.
  deep    detailed description (wider beam search), slower and only slightly better.

In scan mode, --detail-if "cat,kitten" also describes in detail, in the same run, the images whose
caption or text contains one of the words (English, case-insensitive), at most --max-detail of them.

--find "red dress,gown" is for searching a folder: it prints in full only the images that match (and
describes them in detail), and the rest as one short line each. A comma separates alternatives; all
words of one alternative must be in the caption, text or detail, as whole words (--detail-if too).

--budget N (default 90) stops starting new work after N seconds, so a call never runs for ever. The
output then says "CHECKED 16 of 500" and NOT FINISHED: run the same command again, the checked
images come from the cache at once and the run goes on from there, so every run reports everything
found so far. Keep the budget under 2 minutes for OpenCode: its shell tool moves longer commands to
the background, and the agent loses the output.

Cache: every result is a plain text file in
%LOCALAPPDATA%\\useful-scripts\\image-describer\\cache\\<model>\\<sha256 of the image>\\<result>.txt
(caption, ocr, detail, deep), plus paths.txt with the paths the image was last seen under. Keyed by
content, so renaming or moving an image keeps its cache and copies share it; another model starts an
empty folder. When every requested result is cached the model is not loaded at all. --no-cache
ignores the cache, --refresh recomputes and overwrites it.

Progress goes to stderr; the results go to stdout.

Usage:
    python describe.py                      # no path: every image in the current folder
    python describe.py IMG_OR_FOLDER [...] [--mode scan|detail|deep] [--detail-if WORDS] [--budget 90]
    python describe.py FOLDER --find "red dress"   # search: matches in full, the rest in one line each
    python describe.py --dir FOLDER ...     # same as giving the folder: every image in it (not recursive)
    python describe.py --list paths.txt ... # one path per line
    add --json for JSON instead of plain text

Model: florence-community/Florence-2-base (0.23B, MIT), downloaded once into the Hugging Face cache.
Captions and OCR are English-only; the model does not get jokes or memes, misreads small or
non-Latin text and may invent small details.
"""
import argparse
import hashlib
import json
import os
import re
import sys
import time

REPO = "florence-community/Florence-2-base"
CACHE_DIR = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"),
                         "useful-scripts", "image-describer", "cache", REPO.split("/")[-1])
CACHE_NAMES = {  # (Florence task, beams) -> cache file name
    ("<CAPTION>", 3): "caption",
    ("<OCR>", 3): "ocr",
    ("<MORE_DETAILED_CAPTION>", 1): "detail",
    ("<MORE_DETAILED_CAPTION>", 3): "deep",
}
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif", ".tif", ".tiff", ".jfif"}
MODES = {  # mode -> list of (field, Florence task, beams)
    "scan": [("caption", "<CAPTION>", 3), ("text", "<OCR>", 3)],
    "detail": [("detail", "<MORE_DETAILED_CAPTION>", 1)],
    "deep": [("detail", "<MORE_DETAILED_CAPTION>", 3)],
}


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def file_hash(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


class Cache:
    """A folder per image content hash with one text file per result and paths.txt."""

    def __init__(self, enabled, refresh):
        self.enabled, self.refresh = enabled, refresh
        self.hits = self.writes = 0

    @staticmethod
    def _file(digest, task, beams):
        return os.path.join(CACHE_DIR, digest, CACHE_NAMES[(task, beams)] + ".txt")

    def get(self, digest, task, beams):
        if not self.enabled or self.refresh:
            return None
        try:
            with open(self._file(digest, task, beams), encoding="utf-8") as f:
                return f.read().strip()
        except FileNotFoundError:
            return None

    def put(self, digest, path, task, beams, text):
        if not self.enabled:
            return
        f = self._file(digest, task, beams)
        os.makedirs(os.path.dirname(f), exist_ok=True)
        with open(f + ".tmp", "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
        os.replace(f + ".tmp", f)
        self.writes += 1
        pf = os.path.join(os.path.dirname(f), "paths.txt")
        try:
            with open(pf, encoding="utf-8") as fh:
                seen = [l.strip() for l in fh if l.strip() and l.strip() != path]
        except FileNotFoundError:
            seen = []
        with open(pf, "w", encoding="utf-8") as fh:
            fh.write("\n".join([path] + seen[:4]) + "\n")


def images_in(folder):
    return sorted(
        os.path.join(folder, n) for n in os.listdir(folder)
        if os.path.splitext(n)[1].lower() in IMAGE_EXT
    )


def describe_folder(folder):
    """What a folder holds instead of images, for a clear message: '3 .md, 1 folder'."""
    exts, dirs = {}, 0
    for n in os.listdir(folder):
        if os.path.isdir(os.path.join(folder, n)):
            dirs += 1
        else:
            e = os.path.splitext(n)[1].lower() or "no extension"
            exts[e] = exts.get(e, 0) + 1
    parts = [f"{c} {e}" for e, c in sorted(exts.items(), key=lambda x: -x[1])[:5]]
    if dirs:
        parts.append(f"{dirs} folder(s)")
    return ", ".join(parts) or "nothing"


def collect_paths(a):
    """Image paths in input order, and problems with the inputs (missing, not an image, no images)."""
    paths, problems = [], []

    def add_folder(folder):
        found = images_in(folder)
        if not found:
            problems.append(f"{folder}: folder has no image files (it has: {describe_folder(folder)})")
        paths.extend(found)

    def add(p):
        if os.path.isdir(p):
            add_folder(p)
        elif not os.path.exists(p):
            problems.append(f"{p}: no such file or folder")
        elif os.path.splitext(p)[1].lower() not in IMAGE_EXT:
            problems.append(f"{p}: not an image file ({os.path.splitext(p)[1] or 'no extension'})")
        else:
            paths.append(p)

    inputs = list(a.images)
    if a.list:
        with open(a.list, encoding="utf-8") as f:
            inputs += [line.strip().strip('"') for line in f if line.strip()]
    if a.dir:
        inputs.append(a.dir)
    if not inputs:  # nothing given: the current folder (an agent asked about "here")
        inputs.append(os.getcwd())
    for p in inputs:
        add(p)
    seen, out = set(), []
    for p in paths:
        if p not in seen:
            seen.add(p)
            out.append(p)
    return out, problems


class Florence:
    def __init__(self, threads):
        import torch
        from transformers import AutoProcessor, Florence2ForConditionalGeneration
        from transformers.utils import logging as hf_logging

        hf_logging.set_verbosity_error()
        hf_logging.disable_progress_bar()
        if threads:
            torch.set_num_threads(threads)
        self.torch = torch
        self.processor = AutoProcessor.from_pretrained(REPO)
        self.model = Florence2ForConditionalGeneration.from_pretrained(REPO, dtype=torch.float32).eval()

    def run(self, image, task, beams, max_tokens=256):
        inputs = self.processor(text=task, images=image, return_tensors="pt")
        with self.torch.inference_mode():
            ids = self.model.generate(
                input_ids=inputs["input_ids"],
                pixel_values=inputs["pixel_values"],
                max_new_tokens=max_tokens,
                num_beams=beams,
                do_sample=False,
            )
        raw = self.processor.batch_decode(ids, skip_special_tokens=False)[0]
        parsed = self.processor.post_process_generation(raw, task=task, image_size=image.size)
        text = parsed.get(task, raw) if isinstance(parsed, dict) else parsed
        return " ".join(str(text).split())


def clean_ocr(text):
    """OCR returns junk or nothing on images without text: keep only something readable."""
    letters = sum(ch.isalnum() for ch in text)
    return text if letters >= 3 else ""


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("images", nargs="*", help="image paths or folders")
    ap.add_argument("--dir", help="describe every image in this folder")
    ap.add_argument("--list", help="text file with one image path per line")
    ap.add_argument("--mode", choices=MODES, default="scan")
    ap.add_argument("--detail-if", default="", help="scan mode: comma-separated English words")
    ap.add_argument("--find", default="", help="scan mode: comma-separated English words; print in full "
                    "only the images that have one of them, with details")
    ap.add_argument("--max-detail", type=int, default=5, help="new detailed descriptions per run")
    ap.add_argument("--budget", type=float, default=90, help="seconds before starting no new work (default 90)")
    ap.add_argument("--threads", type=int, default=0, help="CPU threads for torch (0: torch default)")
    ap.add_argument("--json", action="store_true", help="print JSON instead of plain text")
    ap.add_argument("--no-cache", action="store_true", help="do not read or write the cache")
    ap.add_argument("--refresh", action="store_true", help="recompute and overwrite cached results")
    a = ap.parse_args()

    paths, problems = collect_paths(a)
    sys.stdout.reconfigure(encoding="utf-8")
    for pr in problems:
        log("skip: " + pr)
    if not paths:
        print("NO IMAGES FOUND. Nothing to describe:")
        for pr in problems:
            print("  " + pr)
        print("Do not retry with other options: there are no image files in what was given.")
        sys.exit(2)
    find = [w.strip().lower() for w in a.find.split(",") if w.strip()]
    words = find or [w.strip().lower() for w in a.detail_if.split(",") if w.strip()]

    t0 = time.perf_counter()
    cache = Cache(not a.no_cache, a.refresh)
    log(f"{len(paths)} image(s), mode {a.mode}" + (f", details for: {', '.join(words)}" if words else "")
        + f", budget {a.budget:.0f}s, cache " + ("off" if a.no_cache else ("refresh" if a.refresh else CACHE_DIR)))

    fl = None  # the model loads only when something is not in the cache

    def model():
        nonlocal fl
        if fl is None:
            log("loading Florence-2 model...")
            t = time.perf_counter()
            fl = Florence(a.threads)
            log(f"model loaded in {time.perf_counter() - t:.1f}s")
        return fl

    def over_budget():
        return time.perf_counter() - t0 > a.budget

    results = {p: {"path": p} for p in paths}
    digests = {}  # path -> content hash
    images = {}

    def load(p):
        if p not in images:
            from PIL import Image
            with Image.open(p) as im:
                images[p] = im.convert("RGB")
        return images[p]

    def do(p, steps, n, total_n):
        r = results[p]
        name = os.path.basename(p)
        try:
            if p not in digests:
                digests[p] = file_hash(p)
            digest = digests[p]
            for field, task, beams in steps:
                cached = cache.get(digest, task, beams)
                if cached is not None:
                    r[field] = cached
                    cache.hits += 1
                    log(f"[{n}/{total_n}] {field:<7} cached        {name}")
                    continue
                m = model()
                log(f"[{n}/{total_n}] {field:<7} computing...  {name}")
                t = time.perf_counter()
                out = m.run(load(p), task, beams)
                out = clean_ocr(out) if task == "<OCR>" else out
                dt = time.perf_counter() - t
                r[field] = out
                cache.put(digest, p, task, beams, out)
                log(f"[{n}/{total_n}] {field:<7} done in {dt:4.1f}s {name}")
        except Exception as e:  # one bad file must not stop the batch
            r["error"] = f"{type(e).__name__}: {e}"
            log(f"[{n}/{total_n}] error: {r['error']}")

    # "red dress,gown": a comma separates alternatives; every word of one alternative must be there,
    # as a whole word (so "red" does not match "covered"), with an optional plural ending.
    terms = [[re.compile(r"\b" + re.escape(x) + r"(s|es)?\b") for x in w.split()] for w in words]

    def is_match(r):
        hay = " ".join(r.get(f, "") for f in ("caption", "text", "detail")).lower()
        return any(all(rx.search(hay) for rx in term) for term in terms)

    # One pass: scan an image and, if it matches the words, describe it in detail at once, so that
    # a run stopped by the budget has complete results for everything it checked.
    want_detail = a.mode == "scan" and bool(words)
    (d_field, d_task, d_beams), = MODES["detail"]
    left, done, matched, detailed, new_details = [], 0, [], [], 0
    for i, p in enumerate(paths, 1):
        if over_budget() and done:  # always describe at least one image per call
            left.append(p)
            continue
        do(p, MODES[a.mode], i, len(paths))
        done += 1
        r = results[p]
        if want_detail and "error" not in r:
            cached = cache.get(digests[p], d_task, d_beams)
            if cached is not None:  # free: an earlier run made it, and it helps the match
                r[d_field] = cached
            elif is_match(r):
                if new_details >= a.max_detail:
                    r["note"] = "matched; no detail yet (over --max-detail for one run)"
                elif over_budget():
                    r["note"] = "matched; no detail yet (out of time in this run)"
                else:
                    do(p, MODES["detail"], i, len(paths))
                    new_details += 1
            if is_match(r):
                matched.append(p)
                if r.get(d_field):
                    detailed.append(p)
        images.pop(p, None)
    if left:
        log(f"budget of {a.budget:.0f}s reached: {len(left)} image(s) left for the next run")
    if words:
        log(f"{len(matched)} image(s) match {', '.join(words)}"
            + (f": {', '.join(os.path.basename(p) for p in matched)}" if matched else ""))

    total = time.perf_counter() - t0
    checked = [p for p in paths if p not in set(left)]
    status = f"CHECKED {done} of {len(paths)} images"
    status += f", {len(left)} NOT CHECKED YET" if left else " (all of them)"
    status += f", in {total:.0f}s"
    status += f", {cache.hits} result(s) from cache" if cache.enabled and not a.refresh else ""
    status += ", model not loaded" if fl is None else ""
    match_line = ""
    if words:
        match_line = f"MATCHES for {', '.join(words)}: {len(matched)}" + (" so far" if left else "")
    more = ""
    if left:
        more = (f"NOT FINISHED: {len(left)} of {len(paths)} images are not checked yet. To continue, run the "
                "same command again: checked images are cached, the next run goes on from here.")
    log(f"done in {total:.1f}s; cache: {cache.hits} hit(s), {cache.writes} new result(s) saved")

    if a.json:
        print(json.dumps({"checked": done, "total": len(paths), "finished": not left,
                          "matches": matched if words else None,
                          "results": [results[p] for p in checked],
                          "not_checked": left, "skipped": problems}, ensure_ascii=False, indent=2))
        return

    def block(i, p):
        r = results[p]
        print(f"\n[{i}] {p}")
        for field in ("caption", "text", "detail", "note", "error"):
            if field == "text" and "caption" in r and not r.get("text"):
                print("  text: (none)")
            elif r.get(field):
                print(f"  {field}: {r[field]}")

    print(status)
    if match_line:
        print(match_line)
    if problems:
        print("Skipped:")
        for pr in problems:
            print("  " + pr)
    index = {p: i for i, p in enumerate(paths, 1)}
    if find:
        for p in matched:
            block(index[p], p)
        rest = [p for p in checked if p not in set(matched)]
        if rest and len(rest) <= 150:
            print(f"\nChecked, no match ({len(rest)}), short captions:")
            for p in rest:
                r = results[p]
                line = r.get("caption") or r.get("error") or ""
                text = r.get("text", "")
                if text:
                    line += f" | text: {text[:60]}" + ("..." if len(text) > 60 else "")
                print(f"  {os.path.basename(p)}: {line}")
        elif rest:
            print(f"\nChecked, no match: {len(rest)} images (too many to list).")
    else:
        for p in checked:
            block(index[p], p)
    if more:
        print("\n" + more)


if __name__ == "__main__":
    main()
