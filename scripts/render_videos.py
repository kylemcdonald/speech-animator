#!/usr/bin/env python3
import argparse
import bisect
import datetime as dt
import difflib
import json
import math
import os
import re
import subprocess
import sys
import time
import unicodedata
import urllib.error
import urllib.request
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


WIDTH = 1920
HEIGHT = 1080
FPS = 60
THEATER_ANIMATION_SECONDS = 0.35


def utc_now() -> str:
    return dt.datetime.now(dt.UTC).isoformat().replace("+00:00", "Z")


def load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export ") :].strip()
        value = value.strip().strip("'\"")
        os.environ.setdefault(key, value)


def request_json(method: str, url: str, api_key: str, body: dict | None = None, data: bytes | None = None) -> dict:
    headers = {"authorization": api_key}
    payload = data
    if body is not None:
        payload = json.dumps(body).encode("utf-8")
        headers["content-type"] = "application/json"
    request = urllib.request.Request(url, data=payload, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=180) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code} {url}: {detail}") from exc


def with_retries(fn, attempts: int = 4, base_sleep: float = 2.0):
    last_exc = None
    for attempt in range(attempts):
        try:
            return fn()
        except Exception as exc:
            last_exc = exc
            if attempt == attempts - 1:
                break
            time.sleep(base_sleep * (2**attempt))
    raise last_exc


def write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def upload_file(path: Path, base_url: str, api_key: str) -> str:
    data = path.read_bytes()
    response = with_retries(
        lambda: request_json(
            "POST",
            f"{base_url}/v2/upload",
            api_key,
            data=data,
        )
    )
    upload_url = response.get("upload_url")
    if not upload_url:
        raise RuntimeError(f"upload response missing upload_url for {path.name}")
    return upload_url


def submit_transcript(upload_url: str, base_url: str, api_key: str) -> dict:
    preferred = {
        "audio_url": upload_url,
        "speech_models": ["universal-3-pro", "universal-2"],
        "punctuate": True,
        "format_text": True,
    }
    fallback = {
        "audio_url": upload_url,
        "punctuate": True,
        "format_text": True,
    }
    try:
        return with_retries(lambda: request_json("POST", f"{base_url}/v2/transcript", api_key, body=preferred))
    except RuntimeError:
        return with_retries(lambda: request_json("POST", f"{base_url}/v2/transcript", api_key, body=fallback))


def get_transcript(transcript_id: str, base_url: str, api_key: str) -> dict:
    return with_retries(lambda: request_json("GET", f"{base_url}/v2/transcript/{transcript_id}", api_key))


def get_or_create_transcript(audio_path: Path, cache_path: Path, base_url: str, api_key: str, poll_interval: float) -> dict:
    payload = None
    if cache_path.exists():
        payload = json.loads(cache_path.read_text(encoding="utf-8"))
        if payload.get("status") == "completed" and payload.get("words"):
            return payload

    upload_url = payload.get("upload_url") if payload else None
    transcript_id = payload.get("id") if payload else None
    if not transcript_id:
        print(f"upload {audio_path.name}", flush=True)
        upload_url = upload_file(audio_path, base_url, api_key)
        submitted = submit_transcript(upload_url, base_url, api_key)
        transcript_id = submitted.get("id")
        if not transcript_id:
            raise RuntimeError(f"submit response missing id for {audio_path.name}: {submitted}")
        submitted["upload_url"] = upload_url
        submitted["updated_at"] = utc_now()
        write_json(cache_path, submitted)

    while True:
        result = get_transcript(transcript_id, base_url, api_key)
        result["upload_url"] = upload_url
        result["updated_at"] = utc_now()
        write_json(cache_path, result)
        status = result.get("status")
        if status == "completed":
            return result
        if status == "error":
            raise RuntimeError(f"AssemblyAI error for {audio_path.name}: {result.get('error') or 'unknown error'}")
        print(f"poll {audio_path.name}: {status or 'processing'}", flush=True)
        time.sleep(poll_interval)


def normalize_token(text: str) -> str:
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    normalized = ascii_text.lower().replace("&", "and")
    normalized = re.sub(r"[^a-z0-9]+", "", normalized)
    if normalized == "okay":
        return "ok"
    return normalized


def normalized_text(text: str) -> str:
    return " ".join(token for token in (normalize_token(part) for part in display_tokens(text)) if token)


def display_tokens(text: str) -> list[str]:
    tokens = []
    for raw_token in re.findall(r"\S+", text.strip()):
        current = ""
        for piece in re.split(r"([—–]+)", raw_token):
            if not piece:
                continue
            if re.fullmatch(r"[—–]+", piece):
                if current:
                    tokens.append(f"{current}{piece}")
                    current = ""
                elif tokens:
                    tokens[-1] = f"{tokens[-1]}{piece}"
                else:
                    tokens.append(piece)
                continue
            if current:
                tokens.append(current)
            current = piece
        if current:
            tokens.append(current)
    return tokens


def load_supplied_transcripts(path: Path) -> list[str]:
    if not path.exists():
        return []
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".json":
        payload = json.loads(text)
        if isinstance(payload, list):
            return [str(item).strip() for item in payload if str(item).strip()]
        if isinstance(payload, dict):
            return [str(item).strip() for item in payload.values() if str(item).strip()]
        raise RuntimeError(f"Unsupported transcript JSON shape: {path}")
    return [part.strip() for part in re.split(r"\n\s*\n", text) if part.strip()]


def load_timing_overrides(path: Path) -> dict:
    if not path.exists():
        return {}
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise RuntimeError(f"Timing overrides must be a JSON object: {path}")
    return payload


def assign_supplied_texts(items: list[dict], supplied_transcripts: list[str]) -> dict[str, str]:
    if not supplied_transcripts:
        return {}
    candidates = []
    for text_index, text in enumerate(supplied_transcripts):
        supplied = normalized_text(text)
        for item_index, item in enumerate(items):
            assembly = normalized_text(item["assembly"].get("text") or "")
            ratio = difflib.SequenceMatcher(None, supplied, assembly, autojunk=False).ratio()
            candidates.append((ratio, text_index, item_index))

    assigned_texts: dict[str, str] = {}
    used_texts = set()
    used_items = set()
    for ratio, text_index, item_index in sorted(candidates, reverse=True):
        if ratio < 0.48 or text_index in used_texts or item_index in used_items:
            continue
        item = items[item_index]
        assigned_texts[item["stem"]] = supplied_transcripts[text_index]
        used_texts.add(text_index)
        used_items.add(item_index)
        print(f"matched supplied text {text_index + 1} -> {item['stem']} ({ratio:.2f})", flush=True)

    if len(used_texts) != len(supplied_transcripts):
        missing = len(supplied_transcripts) - len(used_texts)
        print(f"warning: {missing} supplied transcript(s) did not confidently match a WAV", flush=True)
    return assigned_texts


def normalize_words(result: dict) -> list[dict]:
    words = []
    for index, word in enumerate(result.get("words") or []):
        start_ms = word.get("start")
        end_ms = word.get("end")
        text = str(word.get("text") or "").strip()
        if not text or not isinstance(start_ms, int) or not isinstance(end_ms, int):
            continue
        words.append(
            {
                "index": index,
                "text": text,
                "start": start_ms / 1000.0,
                "end": end_ms / 1000.0,
                "confidence": word.get("confidence"),
            }
        )
    return words


def interpolate_times(count: int, start: float, end: float) -> list[tuple[float, float]]:
    if count <= 0:
        return []
    if end <= start:
        end = start + 0.12 * count
    span = end - start
    return [(start + span * i / count, start + span * (i + 1) / count) for i in range(count)]


def align_display_words(display: list[str], assembly: list[dict], duration: float) -> list[dict]:
    if not display:
        display = [word["text"] for word in assembly]
    if not assembly:
        return [
            {"text": text, "start": start, "end": end}
            for text, (start, end) in zip(display, interpolate_times(len(display), 0.15, max(0.3, duration - 0.15)))
        ]

    target_norm = [normalize_token(word) for word in display]
    assembly_norm = [normalize_token(word["text"]) for word in assembly]
    aligned: list[dict | None] = [None] * len(display)
    matcher = difflib.SequenceMatcher(None, target_norm, assembly_norm, autojunk=False)

    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            for target_index, assembly_index in zip(range(i1, i2), range(j1, j2)):
                source = assembly[assembly_index]
                aligned[target_index] = {"text": display[target_index], "start": source["start"], "end": source["end"]}
            continue

        target_count = i2 - i1
        source_count = j2 - j1
        if target_count == 0:
            continue

        if source_count == target_count:
            for offset in range(target_count):
                source = assembly[j1 + offset]
                aligned[i1 + offset] = {"text": display[i1 + offset], "start": source["start"], "end": source["end"]}
            continue

        if source_count > 0:
            times = interpolate_times(target_count, assembly[j1]["start"], assembly[j2 - 1]["end"])
        else:
            prev_end = aligned[i1 - 1]["end"] if i1 > 0 and aligned[i1 - 1] else 0.0
            next_start = assembly[j1]["start"] if j1 < len(assembly) else duration
            times = interpolate_times(target_count, prev_end, next_start)
        for offset, (start, end) in enumerate(times):
            aligned[i1 + offset] = {"text": display[i1 + offset], "start": start, "end": end}

    for index, word in enumerate(aligned):
        if word is not None:
            continue
        prev_end = aligned[index - 1]["end"] if index > 0 and aligned[index - 1] else 0.0
        next_start = duration
        for later in aligned[index + 1 :]:
            if later is not None:
                next_start = later["start"]
                break
        start, end = interpolate_times(1, prev_end, next_start)[0]
        aligned[index] = {"text": display[index], "start": start, "end": end}

    last_end = 0.0
    for word in aligned:
        word["start"] = max(0.0, min(duration, float(word["start"])))
        word["end"] = min(duration, max(word["start"] + 0.03, min(duration, float(word["end"]))))
        if word["start"] < last_end:
            word["start"] = last_end
        if word["end"] < word["start"]:
            word["end"] = word["start"] + 0.03
        last_end = word["end"]
    return aligned


def apply_manual_timing_overrides(stem: str, words: list[dict], duration: float, timing_overrides: dict) -> list[dict]:
    overrides = timing_overrides.get(stem, [])
    if not overrides:
        return words
    counts: dict[str, int] = {}
    for word in words:
        text = word["text"]
        counts[text] = counts.get(text, 0) + 1
        for override in overrides:
            if text != override["text"] or counts[text] != override.get("occurrence", 1):
                continue
            if "start" in override:
                word["start"] = max(0.0, min(duration, float(override["start"])))
            if "end" in override:
                word["end"] = max(word["start"] + 0.03, min(duration, float(override["end"])))
    return words


def ffprobe_duration(path: Path) -> float:
    result = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(path),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return float(result.stdout.strip())


def find_font_path() -> str | None:
    candidates = [
        "/System/Library/Fonts/Supplemental/Arial.ttf",
        "/System/Library/Fonts/Supplemental/Helvetica.ttf",
        "/Library/Fonts/Arial.ttf",
        "/System/Library/Fonts/SFNS.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ]
    for candidate in candidates:
        if Path(candidate).exists():
            return candidate
    return None


def text_size(draw: ImageDraw.ImageDraw, font: ImageFont.ImageFont, text: str) -> tuple[int, int]:
    left, top, right, bottom = draw.textbbox((0, 0), text, font=font)
    return math.ceil(right - left), math.ceil(bottom - top)


def suppress_space_after(text: str) -> bool:
    return bool(re.search(r"[—–]$", text))


def layout_words(words: list[dict], font: ImageFont.ImageFont, paragraph_width: int) -> tuple[list[dict], float]:
    probe = Image.new("RGB", (1, 1))
    draw = ImageDraw.Draw(probe)
    space_width, _ = text_size(draw, font, " ")
    line_height = font.size * 1.65 if hasattr(font, "size") else 56

    x = 0
    y = 0.0
    positioned = []
    for word in words:
        word_width, _ = text_size(draw, font, word["text"])
        if positioned and x + word_width > paragraph_width:
            x = 0
            y += line_height
        positioned.append({**word, "x": x, "y": y, "width": word_width})
        x += word_width
        if not suppress_space_after(word["text"]):
            x += space_width

    block_height = line_height if positioned else line_height
    if positioned:
        block_height = positioned[-1]["y"] + line_height
    return positioned, block_height


def css_ease(progress: float) -> float:
    progress = max(0.0, min(1.0, progress))
    return 1 - (1 - progress) ** 3


def render_frame(words: list[dict], starts: list[float], t: float, font: ImageFont.ImageFont) -> Image.Image:
    visible_count = bisect.bisect_right(starts, t)
    visible_words = words[:visible_count]
    paragraph_width = min(880, int(WIDTH * 0.86))
    layout, block_height = layout_words(visible_words, font, paragraph_width)

    image = Image.new("RGB", (WIDTH, HEIGHT), (0, 0, 0))
    if not layout:
        return image

    overlay = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    left = (WIDTH - paragraph_width) / 2
    top = (HEIGHT - block_height) / 2
    for word in layout:
        age = t - word["start"]
        if age < 0:
            continue
        progress = css_ease(age / THEATER_ANIMATION_SECONDS)
        alpha = int(255 * progress)
        offset_y = 6 * (1 - progress)
        draw.text(
            (left + word["x"], top + word["y"] + offset_y),
            word["text"],
            font=font,
            fill=(255, 255, 255, alpha),
        )
    return Image.alpha_composite(image.convert("RGBA"), overlay).convert("RGB")


def render_video(audio_path: Path, output_path: Path, words: list[dict], duration: float, crf: int) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    font_size = round(min(max(22, WIDTH * 0.032), 34))
    font_path = find_font_path()
    font = ImageFont.truetype(font_path, font_size) if font_path else ImageFont.load_default(size=font_size)
    starts = [word["start"] for word in words]
    frame_count = math.ceil(duration * FPS)
    command = [
        "ffmpeg",
        "-y",
        "-loglevel",
        "error",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-s",
        f"{WIDTH}x{HEIGHT}",
        "-r",
        str(FPS),
        "-i",
        "-",
        "-i",
        str(audio_path),
        "-map",
        "0:v:0",
        "-map",
        "1:a:0",
        "-c:v",
        "libx264",
        "-preset",
        "medium",
        "-crf",
        str(crf),
        "-pix_fmt",
        "yuv420p",
        "-r",
        str(FPS),
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        "-ar",
        "48000",
        "-shortest",
        "-movflags",
        "+faststart",
        str(output_path),
    ]
    print(f"render {output_path.name}: {frame_count} frames", flush=True)
    process = subprocess.Popen(command, stdin=subprocess.PIPE)
    try:
        assert process.stdin is not None
        for frame in range(frame_count):
            t = frame / FPS
            image = render_frame(words, starts, t, font)
            process.stdin.write(image.tobytes())
            if frame and frame % (FPS * 5) == 0:
                print(f"  {output_path.name}: {frame / FPS:.0f}s/{duration:.1f}s", flush=True)
    except BrokenPipeError as exc:
        raise RuntimeError(f"ffmpeg stopped while rendering {output_path}") from exc
    finally:
        if process.stdin:
            process.stdin.close()
    returncode = process.wait()
    if returncode:
        raise RuntimeError(f"ffmpeg failed for {output_path} with exit code {returncode}")


def write_alignment(path: Path, audio_path: Path, supplied_text: str | None, assembly: dict, words: list[dict], duration: float) -> None:
    write_json(
        path,
        {
            "schema_version": 1,
            "created_at": utc_now(),
            "audio": str(audio_path),
            "duration": duration,
            "source_text": supplied_text,
            "assemblyai_text": assembly.get("text") or "",
            "assemblyai_confidence": assembly.get("confidence"),
            "words": words,
        },
    )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Render vibes-theater text animations for data/*.wav.")
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    parser.add_argument("--output-dir", type=Path, default=Path("output"))
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    parser.add_argument("--base-url", default="https://api.assemblyai.com")
    parser.add_argument("--poll-interval", type=float, default=2.0)
    parser.add_argument("--crf", type=int, default=18)
    parser.add_argument("--force-transcribe", action="store_true")
    parser.add_argument("--force-render", action="store_true")
    parser.add_argument("--only", nargs="*", help="Optional file stems, e.g. ai-1 ai-2")
    parser.add_argument("--transcripts-file", type=Path, default=Path("transcripts.txt"))
    parser.add_argument("--timing-overrides-file", type=Path, default=Path("timing-overrides.json"))
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    load_dotenv(args.env_file)
    api_key = os.environ.get("ASSEMBLYAI_API_KEY")
    if not api_key:
        raise RuntimeError("ASSEMBLYAI_API_KEY is missing")

    audio_paths = sorted(args.data_dir.glob("*.wav"))
    if args.only:
        allowed = set(args.only)
        audio_paths = [path for path in audio_paths if path.stem in allowed]
    if not audio_paths:
        raise RuntimeError(f"No WAV files found in {args.data_dir}")

    supplied_transcripts = load_supplied_transcripts(args.transcripts_file)
    timing_overrides = load_timing_overrides(args.timing_overrides_file)
    cache_dir = args.output_dir / "assemblyai"
    alignment_dir = args.output_dir / "alignments"
    items = []
    for audio_path in audio_paths:
        stem = audio_path.stem
        cache_path = cache_dir / f"{stem}.json"
        if args.force_transcribe and cache_path.exists():
            cache_path.unlink()
        duration = ffprobe_duration(audio_path)
        assembly = get_or_create_transcript(audio_path, cache_path, args.base_url, api_key, args.poll_interval)
        assembly_words = normalize_words(assembly)
        items.append(
            {
                "audio_path": audio_path,
                "stem": stem,
                "duration": duration,
                "assembly": assembly,
                "assembly_words": assembly_words,
            }
        )

    supplied_by_stem = assign_supplied_texts(items, supplied_transcripts)

    for item in items:
        audio_path = item["audio_path"]
        stem = item["stem"]
        output_path = args.output_dir / f"{stem}.mp4"
        duration = item["duration"]
        assembly = item["assembly"]
        assembly_words = item["assembly_words"]
        supplied_text = supplied_by_stem.get(stem)
        target_text = supplied_text or (assembly.get("text") or "")
        words = align_display_words(display_tokens(target_text), assembly_words, duration)
        words = apply_manual_timing_overrides(stem, words, duration, timing_overrides)
        write_alignment(alignment_dir / f"{stem}.json", audio_path, supplied_text, assembly, words, duration)
        print(f"aligned {stem}: display_words={len(words)} assembly_words={len(assembly_words)}", flush=True)
        if output_path.exists() and not args.force_render:
            print(f"skip render {output_path}", flush=True)
            continue
        render_video(audio_path, output_path, words, duration, args.crf)

    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        raise SystemExit(1)
