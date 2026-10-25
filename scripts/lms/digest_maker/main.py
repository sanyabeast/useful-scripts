#!/usr/bin/env python3
"""
Usage:
    python main.py --config path/to/config.yaml

Creates a news digest for the last 24 hours using Gemini Deep Research
and saves it as a Markdown file.
"""

import argparse
import os
import re
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import yaml
from google import genai

AGENT = "deep-research-preview-04-2026"
POLL_SECONDS = 10
TIMEOUT_SECONDS = 60 * 60
FORBIDDEN_FILENAME_CHARS = '<>:"/\\|?*'


def field(obj, name, default=None):
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def load_config(path: Path) -> dict:
    if not path.is_file():
        raise FileNotFoundError(f"Config not found: {path}")
    with path.open("r", encoding="utf-8") as f:
        data = yaml.safe_load(f)
    if not isinstance(data, dict):
        raise ValueError("Config must be a YAML mapping.")
    return data


def resolve_api_key(config: dict) -> str:
    key = str(config.get("gemini_api_key") or "").strip()
    if key:
        return key
    for env_name in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        value = os.environ.get(env_name, "").strip()
        if value:
            return value
    raise ValueError(
        "Gemini API key is missing. Set gemini_api_key in the config "
        "or GEMINI_API_KEY / GOOGLE_API_KEY in the environment."
    )


def resolve_topics(config: dict) -> list[str]:
    topics = config.get("topics")
    if not isinstance(topics, list) or not topics:
        raise ValueError("Config must include a non-empty topics list.")
    cleaned = [str(topic).strip() for topic in topics if str(topic).strip()]
    if not cleaned:
        raise ValueError("Config topics list is empty.")
    return cleaned


def resolve_output_dir(config: dict) -> Path:
    raw = str(config.get("output_dir") or "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / "Desktop"


def safe_filename(name: str) -> str:
    cleaned = "".join("_" if c in FORBIDDEN_FILENAME_CHARS else c for c in name).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned or "Digest"


def content_to_text(content) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = []
        for block in content:
            text = field(block, "text")
            block_type = field(block, "type")
            if text and block_type in (None, "text"):
                parts.append(str(text))
        return "\n\n".join(parts).strip()
    text = field(content, "text")
    return str(text).strip() if text else ""


def extract_report_text(interaction) -> str:
    skip_types = {
        "thought",
        "thought_summary",
        "function_call",
        "code_execution",
        "google_search",
        "url_context",
    }
    steps = field(interaction, "steps") or []
    for step in reversed(list(steps)):
        step_type = field(step, "type")
        if step_type in skip_types:
            continue
        text = content_to_text(field(step, "content"))
        if text:
            return text

    outputs = field(interaction, "outputs") or []
    texts = []
    for item in outputs:
        item_type = field(item, "type")
        text = field(item, "text")
        if text and item_type in (None, "text"):
            texts.append(str(text))
    if texts:
        return "\n\n".join(texts).strip()

    output_text = field(interaction, "output_text")
    if output_text:
        return str(output_text).strip()

    raise RuntimeError("Deep Research completed but returned no text output.")


def build_prompt(
    digest_name: str,
    topics: list[str],
    language: str,
    window_start: datetime,
    window_end: datetime,
) -> str:
    topic_lines = "\n".join(f"- {topic}" for topic in topics)
    start = window_start.strftime("%Y-%m-%d %H:%M %Z")
    end = window_end.strftime("%Y-%m-%d %H:%M %Z")
    return f"""Produce a news digest titled "{digest_name}".

Time window: the last 24 hours only, from {start} to {end}.
Include items published or significantly updated in this window.
Do not include older news except one short sentence of context when a story broke in this window.
If a topic has no notable news in this window, write exactly: "No notable news in the last 24 hours."

Topics, in this order, one section each:
{topic_lines}

Output language: {language}
Output format: Markdown only. No preamble, no closing remarks.

Structure:
# {digest_name}
*Coverage: {start} → {end}*

## <Topic>
- Concise bullets for product launches, releases, research, industry news, and significant announcements
- Every claim must include a source URL

Be factual. Prefer primary sources. Do not invent news."""


def get_interaction(client, interaction_id: str):
    get = client.interactions.get
    try:
        return get(id=interaction_id)
    except TypeError:
        return get(interaction_id)


def wait_for_result(client, interaction_id: str):
    deadline = time.time() + TIMEOUT_SECONDS
    last_status = None
    while True:
        interaction = get_interaction(client, interaction_id)
        status = field(interaction, "status")
        if status != last_status:
            print(f"⏳ Status: {status}")
            last_status = status
        if status == "completed":
            return interaction
        if status in ("failed", "cancelled"):
            raise RuntimeError(f"Research {status}: {field(interaction, 'error')}")
        if time.time() >= deadline:
            raise TimeoutError(
                f"Research timed out after {TIMEOUT_SECONDS // 60} minutes "
                f"(interaction id: {interaction_id})."
            )
        time.sleep(POLL_SECONDS)


def run_research(api_key: str, prompt: str):
    client = genai.Client(api_key=api_key)
    interaction = client.interactions.create(
        input=prompt,
        agent=AGENT,
        background=True,
        store=True,
        tools=[{"type": "google_search"}, {"type": "url_context"}],
        agent_config={
            "type": "deep-research",
            "thinking_summaries": "none",
            "visualization": "off",
        },
    )
    interaction_id = field(interaction, "id")
    if not interaction_id:
        raise RuntimeError("Deep Research did not return an interaction id.")
    print(f"🔎 Research started: {interaction_id}")
    completed = wait_for_result(client, interaction_id)
    return extract_report_text(completed)


def main():
    parser = argparse.ArgumentParser(
        description="Create a last-24h news digest with Gemini Deep Research."
    )
    parser.add_argument(
        "--config",
        "-c",
        required=True,
        help="Path to YAML config",
    )
    args = parser.parse_args()

    try:
        config = load_config(Path(args.config))
        api_key = resolve_api_key(config)
        topics = resolve_topics(config)
        digest_name = str(config.get("digest_name") or "").strip()
        if not digest_name:
            raise ValueError("Config must include digest_name.")
        language = str(config.get("language") or "English").strip() or "English"
        output_dir = resolve_output_dir(config)
        output_dir.mkdir(parents=True, exist_ok=True)

        now = datetime.now().astimezone()
        window_start = now - timedelta(hours=24)
        date_stamp = now.strftime("%Y-%m-%d")
        output_path = output_dir / f"{safe_filename(digest_name)} {date_stamp}.md"

        print(f"📄 Digest: {digest_name}")
        print(f"🗣️ Language: {language}")
        print(f"📌 Topics: {', '.join(topics)}")
        print(f"🕒 Window: {window_start.isoformat(timespec='minutes')} → {now.isoformat(timespec='minutes')}")
        print(f"💾 Output: {output_path}")

        prompt = build_prompt(digest_name, topics, language, window_start, now)
        report = run_research(api_key, prompt)
        output_path.write_text(report + "\n", encoding="utf-8")
        print(f"✅ Saved: {output_path}")
    except Exception as exc:
        print(f"❌ {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
