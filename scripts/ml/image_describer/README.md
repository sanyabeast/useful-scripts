# Image Describer

Describes images with [Florence-2-base](https://huggingface.co/florence-community/Florence-2-base) on the CPU, in batches. Made so that text-only LLM agents (OpenCode with a small local Ollama model) can "look" at image files through a subagent.

## Features

- **Batch in, one model load** — give it many images or a folder; the model (0.23B, MIT) loads once per run, 10–15 s
- **Scan mode** (default) — short caption + text found on the image (OCR), about 5 s per image on the CPU
- **Search a folder** — `--find "red dress,gown"` prints in full (with a detailed description) only the images that match, and the rest as one short line each; a comma separates alternatives, all words of one alternative must be present as whole words
- **Details in the same run** — `--detail-if "cat,kitten"` does the same matching but still prints every image in full
- **Detail / deep modes** — detailed description with fast (~8 s per image) or wider beam search
- **Time budget, resumable** — `--budget` (default 90 s) stops starting new work, so a call never hangs an agent; the output says `CHECKED 16 of 500 ... NOT FINISHED`, and running the same command again goes on from there (checked images come from the cache), so each run reports everything found so far
- **Plain text for LLMs** — compact output by default, `--json` for scripts
- **Cache by content** — every result is a plain text file in `%LOCALAPPDATA%\useful-scripts\image-describer\cache\<model>\<sha256>\` (`caption.txt`, `ocr.txt`, `detail.txt`, `deep.txt`, plus `paths.txt` with where the image was last seen); renames and moves keep it, copies share it. If everything is cached the model is not loaded at all. `--no-cache` ignores it, `--refresh` recomputes
- **Progress on stderr** — what it is doing for each image (cached / computing / done in N s), the model load, matches, budget; results on stdout

## Requirements

```bash
pip install -r requirements.txt
```

CPU build of PyTorch is enough. The model (≈0.5 GB) downloads into the Hugging Face cache on the first run. Uses the Florence-2 support built into `transformers` (no remote code).

## Usage

```bash
python describe.py "C:\pics"                                  # scan every image in the folder
python describe.py a.jpg b.png --detail-if "cat,cats,kitten"  # scan + details for matching images
python describe.py a.jpg --mode detail                        # detailed description
python describe.py "C:\pics" --find "red dress"              # search; run again while it says NOT FINISHED
python describe.py "C:\pics" --budget 60 --json
```

Output (plain text):

```
13/13 images in 71s (mode scan, detailed 2 matching: cat, kitten)

[5] C:\pics\pic (13).jpg
  caption: A cat with a cardboard box on its head.
  text: (none)
  detail: The image is a close-up of a cat's face. The cat is an orange tabby ...
```

## Speed (i5-13500HX, 14 threads, 13 test images)

| Mode | Per image |
| --- | --- |
| `<CAPTION>` | ~2.3 s |
| `<OCR>` | ~2.3 s |
| `<MORE_DETAILED_CAPTION>`, 1 beam (`detail`) | ~8 s |
| `<MORE_DETAILED_CAPTION>`, 3 beams (`deep`) | ~19 s, varies 5–32 s |

On a GPU (CUDA, fp16) `deep` takes ~3 s per image; the script defaults to the CPU so it does not compete with an LLM for VRAM.

## Limits

English only. Good at scenes and objects; misses jokes and memes, misreads small or non-Latin text (and often joins words without spaces), miscounts, and may invent small details.

## OpenCode subagent

The subagent `image-looker` (`~/.config/opencode/agents/image-looker.md`) may run only this script, makes at most 3 calls per task and reports what it is unsure about. Local models are told to use it in `~/.config/opencode/AGENTS.md`. Works with Qwen3.5-9B; MiniCPM5-2B was too weak to follow it.
