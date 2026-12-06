#!/usr/bin/env python3
"""
reel_summarizer.py - Fully local Instagram Reel summarizer.

For each public Instagram Reel URL in an input file, this script:
  1. Downloads the reel video with yt-dlp (no login, public reels only).
  2. Transcribes the speech with faster-whisper (local model).
  3. Samples frames and extracts on-screen text with EasyOCR (local model).
  4. Merges the transcript + on-screen text.
  5. Summarizes it into bullet points with a local LLM served by Ollama.
  6. Appends the summary to the output file and deletes the temp video.

No cloud APIs, no API keys, no login. The ONLY network traffic is the reel
download itself (from Instagram) and one-time model downloads during initial
setup. After setup, everything runs offline on localhost.

Usage:
    python reel_summarizer.py -i urls.txt -o reel_summaries.txt

Run `python reel_summarizer.py --help` for all options.
"""

import argparse
import importlib.util
import io
import os
import shutil
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime

import pipeline

# NOTE: heavy dependencies (faster_whisper, easyocr, cv2, yt_dlp, requests)
# are imported lazily inside the functions that need them. This keeps startup
# fast and lets `--help` work before everything is installed.

REQUIRED_MODULES = {
    "yt_dlp": "yt-dlp",
    "faster_whisper": "faster-whisper",
    "easyocr": "easyocr",
    "cv2": "opencv-python-headless",
    "requests": "requests",
}


@dataclass
class ProcessResult:
    """Outcome for one URL. Kept small so a future UI can reuse it."""
    url: str
    status: str
    reason: str = ""
    elapsed: float = 0.0
    retries: int = 0


@dataclass
class RunStats:
    total: int
    already_done: int
    pending: int
    succeeded: int = 0
    skipped: int = 0
    failed: int = 0
    retried: int = 0
    interrupted: bool = False
    skipped_items: list = field(default_factory=list)
    failed_items: list = field(default_factory=list)

    def record(self, result):
        self.retried += result.retries
        if result.status == "success":
            self.succeeded += 1
        elif result.status == "skipped":
            self.skipped += 1
            self.skipped_items.append((result.url, result.reason))
        else:
            self.failed += 1
            self.failed_items.append((result.url, result.reason))


def log(msg=""):
    print(msg, flush=True)


def flush_output(out):
    """Flush and fsync when possible so completed entries survive crashes."""
    out.flush()
    try:
        os.fsync(out.fileno())
    except (AttributeError, io.UnsupportedOperation, OSError, ValueError):
        pass


def find_missing_dependencies():
    """Return installed-package names missing from the current environment."""
    missing = []
    for module, package in REQUIRED_MODULES.items():
        if importlib.util.find_spec(module) is None:
            missing.append(package)
    return missing


def check_dependencies():
    missing = find_missing_dependencies()
    if missing:
        raise SystemExit(
            "\nERROR: missing Python package(s): "
            + ", ".join(missing)
            + "\nInstall them with:  pip install -r requirements.txt"
        )


# Engine: everything that processes a post lives in pipeline.py, re-exported
# here so server.py, bot.py, storage.py and the tests keep using `rs.<name>`
# (and patch.object(rs, "download_reel") still intercepts the shared pipeline).
from pipeline import (  # noqa: E402
    PROMPT_TEMPLATE,
    short_reason,
    run_with_retries,
    resolve_device,
    is_image,
    _fetch_instagram_images,
    detect_platform,
    is_supported_url,
    extract_url,
    extract_urls,
    post_key,
    _MediaTooLong,
    download_reel,
    _parse_vtt,
    fetch_captions,
    transcribe,
    extract_media_text,
    check_ollama,
    summarize,
)


def load_urls(path):
    """Read URLs from a text file, one per line. Skips blanks, '#' comments
    and duplicates."""
    if not os.path.exists(path):
        raise SystemExit(f"Input file not found: {path}")
    urls, seen = [], set()
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line not in seen:
                seen.add(line)
                urls.append(line)
    return urls


def load_done_urls(path):
    """Return the set of URLs that already have an entry in the output file
    (used for resume support)."""
    done = set()
    if not os.path.exists(path):
        return done
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line.startswith("URL:"):
                done.add(line[4:].strip())
    return done


def write_entry(out, url, body):
    """Append one URL + summary block to the output file and flush, so
    progress survives a crash or Ctrl+C."""
    block = (
        "=" * 64 + "\n"
        + f"URL: {url}\n"
        + "-" * 64 + "\n"
        + body.strip() + "\n\n"
    )
    out.write(block)
    flush_output(out)


# --------------------------------------------------------------------------
# CLI pipeline
# --------------------------------------------------------------------------

def process_url(url, out, whisper_model, ocr_reader, args, index, total,
                media_paths=None):
    """Process one URL end-to-end and write exactly one output entry.
    Handles both single reels and multi-slide carousel posts."""
    t0 = time.time()
    log(f"\n[{index}/{total}] {url}")
    media_paths = media_paths or []
    retries_used = 0

    # Download happens here (not in pipeline.process) so the CLI can retry it
    # before committing to the slower transcribe/OCR/summarize steps.
    if media_paths:
        log("  using already downloaded media")
    else:
        log("  downloading...")
        try:
            media_paths, retries_used = run_with_retries(
                lambda: download_reel(
                    url,
                    args.temp_dir_path,
                    retries=args.ytdlp_retries,
                    socket_timeout=args.download_timeout,
                ),
                attempts=args.download_attempts,
                delay=args.retry_delay,
                label="download",
            )
            slide_label = (f"{len(media_paths)} slide(s)"
                           if len(media_paths) > 1 else "1 file")
            log(f"    downloaded {slide_label}")
        except Exception as exc:
            retries_used = getattr(exc, "_retries_used", retries_used)
            reason = short_reason(exc)
            log(f"  ! skipped (download failed): {reason}")
            write_entry(out, url, f"[SKIPPED: download failed - {reason}]")
            return ProcessResult(
                url=url,
                status="skipped",
                reason=reason,
                elapsed=time.time() - t0,
                retries=retries_used,
            )

    try:
        result = pipeline.process(
            url, args.temp_dir_path, whisper_model, ocr_reader,
            args.frame_interval, args.max_frames, args.diff_threshold,
            args.max_chars, args.ollama_model, args.ollama_host,
            args.ollama_num_gpu,
            ytdlp_retries=args.ytdlp_retries,
            socket_timeout=args.download_timeout,
            download_attempts=1,
            retry_delay=0,
            media_paths=media_paths,
        )
        retries_used += result["retries_used"]
        write_entry(out, url, result["summary"])
        elapsed = time.time() - t0
        log(f"  done in {elapsed:.0f}s")
        return ProcessResult(
            url=url,
            status="success",
            elapsed=elapsed,
            retries=retries_used,
        )
    except Exception as exc:
        reason = short_reason(exc)
        log(f"  ! failed (processing failed): {reason}")
        write_entry(out, url, f"[FAILED: processing failed - {reason}]")
        return ProcessResult(
            url=url,
            status="failed",
            reason=reason,
            elapsed=time.time() - t0,
            retries=retries_used,
        )
    finally:
        if not args.keep_temp:
            for path in media_paths:
                if os.path.exists(path):
                    try:
                        os.remove(path)
                    except OSError:
                        pass


# --------------------------------------------------------------------------
# Output
# --------------------------------------------------------------------------
def log_final_report(stats, output_path):
    processed = stats.succeeded + stats.skipped + stats.failed
    if stats.interrupted:
        log("\nInterrupted. Progress so far has been saved.")

    log(f"\nFinished. Summaries written to: {output_path}")
    log(
        "Run summary: "
        f"{processed}/{stats.pending} attempted, "
        f"{stats.succeeded} succeeded, "
        f"{stats.skipped} skipped, "
        f"{stats.failed} failed, "
        f"{stats.retried} retry attempt(s)."
    )

    if stats.skipped_items:
        log(f"\n{len(stats.skipped_items)} URL(s) were skipped:")
        for u, r in stats.skipped_items:
            log(f"  - {u}  ->  {r}")
        log("To retry skipped URLs, delete their entries from the output "
            "file (or use --no-resume) and run again.")

    if stats.failed_items:
        log(f"\n{len(stats.failed_items)} URL(s) failed during processing:")
        for u, r in stats.failed_items:
            log(f"  - {u}  ->  {r}")
        log("These were written as [FAILED] entries so the run can resume "
            "without repeating completed work.")


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def parse_args():
    p = argparse.ArgumentParser(
        description="Summarize public Instagram Reels fully locally "
                    "(no credentials, no cloud).",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("-i", "--input", default="urls.txt",
                   help="Text file with one reel URL per line.")
    p.add_argument("-o", "--output", default="reel_summaries.txt",
                   help="Where to write the summaries.")
    p.add_argument("--whisper-model", default="base",
                   help="faster-whisper model: tiny / base / small / medium / "
                        "large-v3 (smaller = faster).")
    p.add_argument("--ollama-model", default="mistral",
                   help="Local Ollama model used for summarization.")
    p.add_argument("--ollama-host", default="http://localhost:11434",
                   help="Base URL of the local Ollama server.")
    p.add_argument("--device", choices=["auto", "cpu", "cuda"], default="auto",
                   help="Compute device for Whisper / OCR.")
    p.add_argument("--lang", default="en",
                   help="OCR language code(s), comma-separated (e.g. en,es).")
    p.add_argument("--frame-interval", type=float, default=2.0,
                   help="Seconds between sampled frames for OCR.")
    p.add_argument("--max-frames", type=int, default=60,
                   help="Maximum number of frames to OCR per reel.")
    p.add_argument("--diff-threshold", type=float, default=8.0,
                   help="Skip a frame for OCR if it differs from the previous "
                        "one by less than this (0-255 mean pixel diff).")
    p.add_argument("--max-chars", type=int, default=6000,
                   help="Truncate transcript / OCR text fed to the LLM.")
    p.add_argument("--download-attempts", type=int, default=2,
                   help="How many times to try downloading each reel before "
                        "marking it skipped.")
    p.add_argument("--retry-delay", type=float, default=2.0,
                   help="Seconds to wait between download attempts.")
    p.add_argument("--download-timeout", type=int, default=30,
                   help="Socket timeout, in seconds, for yt-dlp downloads.")
    p.add_argument("--ytdlp-retries", type=int, default=3,
                   help="Internal yt-dlp retry count for each download "
                        "attempt.")
    p.add_argument("--temp-dir", default=None,
                   help="Folder for temporary downloads (default: a system "
                        "temp folder, auto-deleted).")
    p.add_argument("--keep-temp", action="store_true",
                   help="Keep downloaded videos instead of deleting them.")
    p.add_argument("--no-resume", action="store_true",
                   help="Regenerate from scratch (overwrite output) instead "
                        "of skipping already-summarized URLs.")
    p.add_argument("--preflight-only", action="store_true",
                   help="Check input, dependencies, device, and Ollama setup "
                        "without downloading or processing reels.")
    p.add_argument("--allow-missing-ollama-model", action="store_true",
                   help="Warn instead of stopping if the selected Ollama model "
                        "is not listed locally.")
    p.add_argument("--ollama-num-gpu", type=int, default=-1,
                   help="Number of GPU layers for Ollama (-1 = Ollama decides, "
                        "0 = CPU only). Use 0 if you get out-of-VRAM errors.")
    return p.parse_args()


def main():
    args = parse_args()

    urls = load_urls(args.input)
    if not urls:
        raise SystemExit(f"No URLs found in {args.input}.")

    resume = not args.no_resume
    done, out_mode = set(), "w"
    if resume and os.path.exists(args.output):
        done = load_done_urls(args.output)
        out_mode = "a"

    pending = [u for u in urls if u not in done]
    stats = RunStats(
        total=len(urls),
        already_done=len(done),
        pending=len(pending),
    )
    log(f"{len(urls)} URL(s) in input | {len(done)} already done | "
        f"{len(pending)} to process.")
    if not pending:
        log("Nothing to do. Use --no-resume to regenerate everything.")
        return

    check_dependencies()

    device, compute_type = resolve_device(args.device)
    use_gpu = device == "cuda"
    log(f"Whisper    : model='{args.whisper_model}', device={device} "
        f"({compute_type})")
    log(f"OCR        : easyocr, gpu={use_gpu}, lang={args.lang}")
    log(f"Summarizer : Ollama model='{args.ollama_model}' at {args.ollama_host}")

    check_ollama(
        args.ollama_host,
        args.ollama_model,
        require_model=not args.allow_missing_ollama_model,
    )

    if args.preflight_only:
        log("\nPreflight OK. Input, dependencies, device selection, and "
            "Ollama connection are ready.")
        return

    log("Loading Whisper model (first run downloads it once)...")
    from faster_whisper import WhisperModel
    whisper_model = WhisperModel(
        args.whisper_model, device=device, compute_type=compute_type
    )

    log("Loading EasyOCR model (first run downloads it once)...")
    import easyocr
    ocr_reader = easyocr.Reader(
        [s.strip() for s in args.lang.split(",") if s.strip()],
        gpu=use_gpu, verbose=False,
    )

    temp_dir = args.temp_dir or tempfile.mkdtemp(prefix="reels_")
    os.makedirs(temp_dir, exist_ok=True)
    args.temp_dir_path = temp_dir

    out = open(args.output, out_mode, encoding="utf-8")
    if out_mode == "w":
        out.write(f"# Instagram Reel Summaries - generated "
                  f"{datetime.now():%Y-%m-%d %H:%M}\n\n")
        flush_output(out)

    try:
        for i, url in enumerate(pending, 1):
            result = process_url(
                url, out, whisper_model, ocr_reader, args, i, len(pending)
            )
            stats.record(result)
    except KeyboardInterrupt:
        stats.interrupted = True
    finally:
        out.close()
        if not args.keep_temp and not args.temp_dir:
            shutil.rmtree(temp_dir, ignore_errors=True)

    log_final_report(stats, args.output)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as e:
        log(f"\nFatal error: {e}")
        sys.exit(1)
