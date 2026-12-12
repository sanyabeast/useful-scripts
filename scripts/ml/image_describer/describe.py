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

--budget N (default 90) stops starting new work after N seconds and lists what was left, so a call
never runs for ever: call again with the leftover images if needed. Keep it under 2 minutes for
OpenCode: its shell tool moves longer commands to the background, and the agent loses the output.

Usage:
    python describe.py IMG_OR_FOLDER [...] [--mode scan|detail|deep] [--detail-if WORDS] [--budget 90]
    python describe.py --dir FOLDER ...     # same as giving the folder: every image in it (not recursive)
    python describe.py --list paths.txt ... # one path per line
    add --json for JSON instead of plain text

Model: florence-community/Florence-2-base (0.23B, MIT), downloaded once into the Hugging Face cache.
Captions and OCR are English-only; the model does not get jokes or memes, misreads small or
non-Latin text and may invent small details.
"""
import argparse
import json
import os
import sys
import time

REPO = "florence-community/Florence-2-base"
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif", ".tif", ".tiff", ".jfif"}
MODES = {  # mode -> list of (field, Florence task, beams)
    "scan": [("caption", "<CAPTION>", 3), ("text", "<OCR>", 3)],
    "detail": [("detail", "<MORE_DETAILED_CAPTION>", 1)],
    "deep": [("detail", "<MORE_DETAILED_CAPTION>", 3)],
}


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def images_in(folder):
    return sorted(
        os.path.join(folder, n) for n in os.listdir(folder)
        if os.path.splitext(n)[1].lower() in IMAGE_EXT
    )


def collect_paths(a):
    paths = []
    for p in a.images:  # a folder given as a path means every image in it
        paths += images_in(p) if os.path.isdir(p) else [p]
    if a.list:
        with open(a.list, encoding="utf-8") as f:
            paths += [line.strip().strip('"') for line in f if line.strip()]
    if a.dir:
        paths += images_in(a.dir)
    seen, out = set(), []
    for p in paths:
        if p not in seen:
            seen.add(p)
            out.append(p)
    return out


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
    ap.add_argument("--max-detail", type=int, default=5)
    ap.add_argument("--budget", type=float, default=90, help="seconds before starting no new work (default 90)")
    ap.add_argument("--threads", type=int, default=0, help="CPU threads for torch (0: torch default)")
    ap.add_argument("--json", action="store_true", help="print JSON instead of plain text")
    a = ap.parse_args()

    paths = collect_paths(a)
    if not paths:
        ap.error("no images given (paths, --dir or --list)")
    words = [w.strip().lower() for w in a.detail_if.split(",") if w.strip()]

    t0 = time.perf_counter()
    from PIL import Image

    fl = Florence(a.threads)
    log(f"model loaded in {time.perf_counter() - t0:.1f}s")

    def over_budget():
        return time.perf_counter() - t0 > a.budget

    results = {p: {"path": p} for p in paths}
    images = {}

    def load(p):
        if p not in images:
            with Image.open(p) as im:
                images[p] = im.convert("RGB")
        return images[p]

    def do(p, steps):
        r = results[p]
        try:
            img = load(p)
            for field, task, beams in steps:
                t = time.perf_counter()
                out = fl.run(img, task, beams)
                r[field] = clean_ocr(out) if task == "<OCR>" else out
                log(f"  {field:<7} {time.perf_counter() - t:4.1f}s  {os.path.basename(p)}")
        except Exception as e:  # one bad file must not stop the batch
            r["error"] = f"{type(e).__name__}: {e}"

    left, done = [], 0
    for p in paths:
        if over_budget() and done:  # always describe at least one image per call
            left.append(p)
            continue
        do(p, MODES[a.mode])
        done += 1

    detailed = []
    if a.mode == "scan" and words:
        for p in paths:
            r = results[p]
            hay = (r.get("caption", "") + " " + r.get("text", "")).lower()
            if "error" in r or p in left or not any(w in hay for w in words):
                continue
            if len(detailed) >= a.max_detail:
                r["note"] = "matched, but over --max-detail"
                continue
            if over_budget():
                r["note"] = "matched, but out of time for details"
                continue
            do(p, MODES["detail"])
            detailed.append(p)
            images.pop(p, None)

    total = time.perf_counter() - t0
    summary = f"{done}/{len(paths)} images in {total:.0f}s (mode {a.mode}"
    summary += f", detailed {len(detailed)} matching: {', '.join(words)})" if words else ")"

    sys.stdout.reconfigure(encoding="utf-8")
    if a.json:
        print(json.dumps({"summary": summary, "results": [results[p] for p in paths if p not in left],
                          "not_processed": left}, ensure_ascii=False, indent=2))
        return
    print(summary)
    for i, p in enumerate(paths, 1):
        if p in left:
            continue
        r = results[p]
        print(f"\n[{i}] {p}")
        for field in ("caption", "text", "detail", "note", "error"):
            if field == "text" and "caption" in r and not r.get("text"):
                print("  text: (none)")
            elif r.get(field):
                print(f"  {field}: {r[field]}")
    if left:
        print(f"\nNOT PROCESSED (out of time), call again with these {len(left)}:")
        for p in left:
            print(f"  {p}")


if __name__ == "__main__":
    main()
