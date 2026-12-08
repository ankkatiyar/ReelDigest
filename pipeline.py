"""
pipeline.py - ReelDigest processing engine.

Everything that touches a post lives here: URL parsing, downloading (with the
Instagram image-carousel fallback), captions, Whisper, EasyOCR, the Ollama
summary, and process() - the one download -> text -> summary flow that both
server.py's worker and reel_summarizer.py's CLI call.

No CLI code, no job queue. Heavier dependencies (faster_whisper, easyocr, cv2,
yt_dlp, requests) are imported lazily inside the functions that need them.
"""

import difflib
import glob
import os
import re
import shutil
import tempfile
import time
from urllib.parse import parse_qs, urlsplit

PROMPT_TEMPLATE = """You summarize Instagram posts (Reels and carousel posts) on any topic.

Below is the automatically extracted spoken transcript and on-screen text. For carousel posts with multiple slides the on-screen text from each slide is separated by "---". The extraction can be noisy, duplicated, or contain recognition errors - use your judgment and ignore obvious noise.

Write a detailed summary as bullet points. Start each top-level line with "- " and put supporting details on indented sub-bullets starting with "    * ". Cover: the main topic and the post's central claim; every tool, product, app, website, person or technique named, each with what it is or does; the key claims, numbers and advice; any concrete steps shown, in order; and any call to action (e.g. "comment X to get the link"). Be specific and factual. Do NOT invent details that are not present in the text. If the content is too sparse to summarize meaningfully, say that in a single bullet.

=== SPOKEN TRANSCRIPT ===
{transcript}

=== ON-SCREEN TEXT ===
{ocr}

=== SUMMARY ==="""


def log(msg=""):
    print(msg, flush=True)


def short_reason(exc, max_len=200):
    """Return a one-line error reason that is useful in logs and output."""
    return str(exc).splitlines()[0][:max_len] or exc.__class__.__name__


def run_with_retries(action, attempts, delay, label):
    """Run an action with simple retries. Returns (value, retries_used)."""
    attempts = max(1, attempts)
    retries_used = 0
    for attempt in range(1, attempts + 1):
        try:
            return action(), retries_used
        except Exception as exc:
            if attempt >= attempts:
                setattr(exc, "_retries_used", retries_used)
                raise
            retries_used += 1
            log(f"    ! {label} failed ({short_reason(exc)}); "
                f"retrying {attempt}/{attempts - 1}...")
            if delay > 0:
                time.sleep(delay)


def resolve_device(choice):
    """Return (device, compute_type) for faster-whisper."""
    if choice == "cpu":
        return "cpu", "int8"
    if choice == "cuda":
        return "cuda", "float16"
    # auto-detect
    try:
        import ctranslate2
        if ctranslate2.get_cuda_device_count() > 0:
            return "cuda", "float16"
    except Exception:
        pass
    return "cpu", "int8"


_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}


def is_image(path):
    return os.path.splitext(path)[1].lower() in _IMAGE_EXTS


# --------------------------------------------------------------------------
# Step 1: download
# --------------------------------------------------------------------------

def _fetch_instagram_images(url, temp_dir, cookies_file, timeout=30):
    """Download image-only carousel or photo posts via Instagram's internal API.

    Called when yt-dlp raises 'No video formats found!' (image-only posts that
    yt-dlp's extractor can't handle).  Requires a valid cookies_file.
    """
    import re as _re
    import requests
    from http.cookiejar import MozillaCookieJar

    m = _re.search(r'instagram\.com/(?:p|reel)/([A-Za-z0-9_-]+)', url)
    if not m:
        raise ValueError(f"Cannot extract shortcode from URL: {url}")
    shortcode = m.group(1)

    # Shortcode → numeric media ID (Instagram's base-64 encoding)
    _ALPHA = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_'
    media_id = 0
    for c in shortcode:
        media_id = media_id * 64 + _ALPHA.index(c)

    jar = MozillaCookieJar()
    jar.load(cookies_file, ignore_discard=True, ignore_expires=True)
    session = requests.Session()
    session.cookies = jar
    session.headers.update({
        'User-Agent': (
            'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
            'AppleWebKit/537.36 (KHTML, like Gecko) '
            'Chrome/131.0.0.0 Safari/537.36'
        ),
        'X-IG-App-ID': '936619743392459',
        'Accept': '*/*',
        'Referer': 'https://www.instagram.com/',
    })

    resp = session.get(
        f'https://www.instagram.com/api/v1/media/{media_id}/info/',
        timeout=timeout,
    )
    resp.raise_for_status()
    items = resp.json().get('items', [])
    if not items:
        raise FileNotFoundError("Instagram API returned no media for this post")

    item = items[0]
    # carousel_media for multi-slide posts; wrap single images in a list
    slides = item.get('carousel_media') or [item]

    paths = []
    for i, slide in enumerate(slides):
        candidates = slide.get('image_versions2', {}).get('candidates', [])
        if not candidates:
            continue
        img_url = candidates[0]['url']   # first candidate = highest resolution
        dest = os.path.join(temp_dir, f"{shortcode}_{i:02d}.jpg")
        img_resp = session.get(img_url, timeout=timeout)
        img_resp.raise_for_status()
        with open(dest, 'wb') as f:
            f.write(img_resp.content)
        log(f"    slide {i + 1}/{len(slides)}: {os.path.basename(dest)}")
        paths.append(dest)

    if not paths:
        raise FileNotFoundError("No images found in Instagram API response")
    return paths


# --------------------------------------------------------------------------
# Supported sources (URL detection + extraction)
# --------------------------------------------------------------------------

# Path-aware patterns for the post/video types we can process today. Profile
# and channel URLs are intentionally excluded — bulk crawling is a later phase.
# Facebook video/reel URL forms (bare profile links are intentionally excluded).
_FB_PATH = (
    r"facebook\.com/(?:watch/?\?v=\d+"
    r"|reel/\d+"
    r"|share/[vr]/[A-Za-z0-9_\-]+"
    r"|[\w.-]+/videos/(?:[\w.-]+/)?\d+)"
    r"|fb\.watch/[A-Za-z0-9_\-]+"
)

_SOURCE_PATTERNS = {
    "instagram": re.compile(r"instagram\.com/(?:reel|p)/[A-Za-z0-9_\-]+", re.I),
    "youtube": re.compile(
        r"(?:youtube\.com/watch\?"
        r"|youtube\.com/shorts/[A-Za-z0-9_\-]+"
        r"|youtu\.be/[A-Za-z0-9_\-]+)",
        re.I,
    ),
    "facebook": re.compile(r"(?:" + _FB_PATH + r")", re.I),
}

# Full-URL matcher for pulling a link out of arbitrary chat text.
_URL_IN_TEXT_RE = re.compile(
    r"https?://(?:www\.|m\.|web\.)?(?:"
    r"instagram\.com/(?:reel|p)/[A-Za-z0-9_\-]+"
    r"|youtube\.com/watch\?[^\s]*"
    r"|youtube\.com/shorts/[A-Za-z0-9_\-]+"
    r"|youtu\.be/[A-Za-z0-9_\-]+"
    r"|" + _FB_PATH +
    r")[^\s]*",
    re.I,
)


def detect_platform(url):
    """Coarse host-based routing: 'instagram' | 'youtube' | 'facebook' | None."""
    u = (url or "").lower()
    if "instagram.com" in u:
        return "instagram"
    if "youtube.com" in u or "youtu.be" in u:
        return "youtube"
    if "facebook.com" in u or "fb.watch" in u:
        return "facebook"
    return None


def is_supported_url(url):
    """True if the URL is a post/video we can process (not a profile/channel)."""
    return any(p.search(url or "") for p in _SOURCE_PATTERNS.values())


def extract_url(text):
    """Pull the first supported post/video URL out of a chunk of text."""
    m = _URL_IN_TEXT_RE.search(text or "")
    return m.group(0) if m else None


def extract_urls(text):
    """Every supported post/video URL in text, in order, one per post."""
    urls, seen = [], set()
    for m in _URL_IN_TEXT_RE.finditer(text or ""):
        key = post_key(m.group(0))
        if key not in seen:
            seen.add(key)
            urls.append(m.group(0))
    return urls


def post_key(url):
    """Stable identity of a post, so the same one matches however it was linked.

    Instagram shortcodes and YouTube ids survive tracking params and www/m
    variants. Anything else falls back to host + path, plus ?v= because
    Facebook's /watch links identify the video that way.
    """
    url = (url or "").strip()
    m = re.search(r"instagram\.com/(?:reel|p)/([A-Za-z0-9_\-]+)", url, re.I)
    if m:
        return f"instagram:{m.group(1)}"
    m = (
        re.search(r"youtube\.com/shorts/([A-Za-z0-9_\-]+)", url, re.I)
        or re.search(r"youtu\.be/([A-Za-z0-9_\-]+)", url, re.I)
        or re.search(r"youtube\.com/watch\?(?:[^\s#]*&)?v=([A-Za-z0-9_\-]+)", url, re.I)
    )
    if m:
        return f"youtube:{m.group(1)}"
    parts = urlsplit(url)
    host = re.sub(r"^(?:www|m|web)\.", "", parts.netloc.lower())
    key = host + parts.path.rstrip("/")
    v = parse_qs(parts.query).get("v")
    return f"{key}?v={v[0]}" if v else key


class _MediaTooLong(Exception):
    """Raised from the yt-dlp match filter when a video exceeds the cap."""


def _duration_filter(max_seconds):
    """yt-dlp match_filter that aborts on over-long videos with a clear error."""
    def _check(info, *, incomplete=False):
        duration = info.get("duration")
        if duration and duration > max_seconds:
            raise _MediaTooLong(
                f"video is {int(duration // 60)}m long; "
                f"limit is {max_seconds // 60}m"
            )
        return None
    return _check


def download_reel(url, temp_dir, retries=3, socket_timeout=30, cookies=None,
                  max_duration=None):
    """Download a reel/video or every slide of a carousel post.
    Returns a list of local file paths (one for reels, multiple for carousels).

    Uses yt-dlp for videos (Instagram reels/carousels, YouTube, Facebook).
    Falls back to a direct Instagram API call for image-only carousel posts
    (yt-dlp raises 'No video formats found!' for those).

    cookies: optional {platform: cookies_file} mapping of Netscape-format
    cookies.txt exported from a logged-in browser. Instagram requires it;
    Facebook needs it for login-walled videos. Only the cookies matching the
    URL's platform are sent to yt-dlp.
    """
    from yt_dlp import YoutubeDL

    before = set(os.listdir(temp_dir))
    _dl_errors: list[str] = []

    cookies = cookies or {}
    platform = detect_platform(url)
    dl_cookies = cookies.get(platform)   # only the matching platform's cookies

    class _Logger:
        def debug(self, msg): pass
        def warning(self, msg): log(f"    yt-dlp: {msg}")
        def error(self, msg):
            log(f"    yt-dlp ERROR: {msg}")
            _dl_errors.append(msg)

    def _base_opts():
        opts = {
            "outtmpl": os.path.join(temp_dir, "%(id)s.%(ext)s"),
            "quiet": True,
            "no_warnings": False,
            "retries": retries,
            "socket_timeout": socket_timeout,
            "logger": _Logger(),
        }
        if dl_cookies and os.path.isfile(dl_cookies):
            opts["cookiefile"] = dl_cookies
        elif dl_cookies:
            log(f"    WARNING: cookies file not found: {dl_cookies}")
        return opts

    log(f"    downloading: {url}")
    if dl_cookies and os.path.isfile(dl_cookies):
        log(f"    cookies: {dl_cookies}")

    # Stage 1: yt-dlp — video reels/carousels and YouTube videos/Shorts
    try:
        opts = _base_opts()
        opts["format"] = "best"
        if max_duration:
            opts["match_filter"] = _duration_filter(max_duration)
        with YoutubeDL(opts) as ydl:
            ydl.extract_info(url, download=True)
    except _MediaTooLong as exc:
        raise ValueError(str(exc)) from None
    except Exception as exc:
        # Stage 2 fallback is Instagram-only: image-only carousels that yt-dlp
        # can't handle. Never attempt it for other platforms.
        if platform != "instagram" or "No video formats found" not in str(exc):
            raise
        log("    no video found; downloading images via Instagram API...")
        ig_cookies = cookies.get("instagram")
        if not (ig_cookies and os.path.isfile(ig_cookies)):
            raise FileNotFoundError(
                "Image carousel detected but no cookies file available. "
                "Set INSTAGRAM_COOKIES_FILE in your .env (see .env.example)."
            )
        _fetch_instagram_images(url, temp_dir, ig_cookies, timeout=socket_timeout)

    after = set(os.listdir(temp_dir))
    new_files = sorted(
        f for f in (after - before)
        if not f.endswith((".part", ".ytdl", ".tmp"))
    )

    if not new_files:
        if _dl_errors:
            # Strip the verbose yt-dlp prefix for a cleaner error message
            msg = _dl_errors[0]
            for prefix in ("[Instagram] ", "ERROR: "):
                msg = msg.replace(prefix, "")
            raise FileNotFoundError(msg.strip())
        raise FileNotFoundError(
            "Instagram returned no media. "
            "Set INSTAGRAM_COOKIES_FILE in your .env (see .env.example)."
        )

    paths = [os.path.join(temp_dir, f) for f in new_files]
    log(f"    found {len(paths)} file(s): {', '.join(new_files)}")
    return paths


# --------------------------------------------------------------------------
# Step 2: transcription
# --------------------------------------------------------------------------

class _SilentLogger:
    def debug(self, msg): pass
    def info(self, msg): pass
    def warning(self, msg): pass
    def error(self, msg): pass


def _parse_vtt(path):
    """Extract plain text from a WebVTT subtitle file, collapsing the rolling
    duplicate lines that YouTube auto-captions produce (each cue repeats the
    previous line plus a new word)."""
    collected = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for raw in f:
            line = raw.strip()
            if (not line or "-->" in line or line.isdigit()
                    or line.startswith(("WEBVTT", "NOTE", "Kind:", "Language:"))):
                continue
            line = re.sub(r"<[^>]+>", "", line).strip()   # strip inline tags
            if not line:
                continue
            if collected:
                last = collected[-1]
                if line == last or line in last:
                    continue
                if last in line:                           # new line supersedes old
                    collected[-1] = line
                    continue
            collected.append(line)
    return " ".join(collected).strip()


def fetch_captions(url, temp_dir, langs=("en",), timeout=30):
    """Fetch existing subtitles/captions for a video via yt-dlp and return them
    as plain text, or '' if none are available.

    Lets YouTube videos skip Whisper entirely: the caption text already exists,
    so we download and parse it instead of transcribing the audio on CPU.
    Prefers human-uploaded subtitles, falls back to auto-generated."""
    from yt_dlp import YoutubeDL

    sub_dir = tempfile.mkdtemp(prefix="subs_", dir=temp_dir)
    opts = {
        "skip_download": True,
        "writesubtitles": True,
        "writeautomaticsub": True,
        "subtitleslangs": list(langs),
        "subtitlesformat": "vtt",
        "outtmpl": os.path.join(sub_dir, "%(id)s.%(ext)s"),
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": timeout,
        "logger": _SilentLogger(),
    }
    try:
        with YoutubeDL(opts) as ydl:
            ydl.extract_info(url, download=True)
        for vtt in sorted(glob.glob(os.path.join(sub_dir, "*.vtt"))):
            text = _parse_vtt(vtt)
            if text:
                log(f"    captions found ({len(text)} chars); skipping Whisper")
                return text
        return ""
    except Exception as exc:
        log(f"    no captions ({short_reason(exc)}); will transcribe with Whisper")
        return ""
    finally:
        shutil.rmtree(sub_dir, ignore_errors=True)


def transcribe(model, video_path):
    """Transcribe speech from the video. faster-whisper reads the audio
    stream directly from the mp4. Returns '' if there is no speech."""
    try:
        segments, _info = model.transcribe(
            video_path, beam_size=5, vad_filter=True
        )
        return " ".join(seg.text.strip() for seg in segments).strip()
    except Exception as e:
        log(f"    ! transcription failed ({e}); continuing without audio text")
        return ""


def transcribe_with_evidence(model, video_path):
    """Return plain transcript and timestamped Whisper segments for one video."""
    try:
        segments, _info = model.transcribe(
            video_path, beam_size=5, vad_filter=True
        )
        evidence = []
        for segment in segments:
            text = segment.text.strip()
            if text:
                evidence.append({
                    "text": text,
                    "start": float(segment.start),
                    "end": float(segment.end),
                })
        return " ".join(s["text"] for s in evidence), evidence
    except Exception as e:
        log(f"    ! transcription failed ({e}); continuing without audio text")
        return "", []


# --------------------------------------------------------------------------
# Step 3: on-screen text (OCR)
# --------------------------------------------------------------------------

def _add_unique(collected, text, ratio=0.9):
    """Add `text` to `collected`, merging near-duplicates. Handles the common
    case of progressively-revealed captions (one line being a superset of
    another)."""
    norm = " ".join(text.split())
    if not norm:
        return
    low = norm.lower()
    for i, existing in enumerate(collected):
        el = existing.lower()
        if low in el:                       # already covered
            return
        if el in low:                       # new line supersedes old
            collected[i] = norm
            return
        if difflib.SequenceMatcher(None, low, el).ratio() >= ratio:
            if len(norm) > len(existing):
                collected[i] = norm
            return
    collected.append(norm)


def extract_and_ocr(video_path, reader, interval, max_frames, diff_threshold):
    """Sample a frame every `interval` seconds, skip frames that are nearly
    identical to the previous OCR'd frame, and run OCR on the rest. Returns
    the de-duplicated on-screen text."""
    import cv2

    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        return ""

    fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    step = max(1, int(round(fps * interval)))

    collected, last_small = [], None
    frame_no, ocr_count = 0, 0
    try:
        while ocr_count < max_frames:
            ok, frame = cap.read()
            if not ok:
                break
            if frame_no % step == 0:
                small = cv2.cvtColor(
                    cv2.resize(frame, (64, 64)), cv2.COLOR_BGR2GRAY
                )
                changed = (
                    last_small is None
                    or cv2.absdiff(small, last_small).mean() > diff_threshold
                )
                if changed:
                    last_small = small
                    rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                    for t in reader.readtext(rgb, detail=0, paragraph=True):
                        _add_unique(collected, t)
                    ocr_count += 1
            frame_no += 1
    finally:
        cap.release()

    return "\n".join(collected)


def ocr_image(path, reader):
    """Run OCR directly on a single image file (carousel image slides)."""
    import cv2
    img = cv2.imread(path)
    if img is None:
        return ""
    rgb = cv2.cvtColor(img, cv2.COLOR_BGR2RGB)
    collected = []
    for t in reader.readtext(rgb, detail=0, paragraph=True):
        _add_unique(collected, t)
    return "\n".join(collected)


def extract_media_text(path, reader, interval, max_frames, diff_threshold):
    """Dispatch to image OCR or video frame OCR based on file type."""
    if is_image(path):
        return ocr_image(path, reader)
    return extract_and_ocr(path, reader, interval, max_frames, diff_threshold)


# --------------------------------------------------------------------------
# Step 4: summarization via Ollama
# --------------------------------------------------------------------------

def check_ollama(host, model, require_model=True):
    """Pre-flight check so we fail fast (once) instead of failing on every
    URL if Ollama is not running."""
    import requests

    try:
        r = requests.get(f"{host}/api/tags", timeout=10)
        r.raise_for_status()
    except Exception as e:
        raise SystemExit(
            f"\nERROR: could not reach Ollama at {host}\n"
            f"Start it first ('ollama serve', or just open the Ollama app), "
            f"then re-run.\nDetails: {e}"
        )

    names = [m.get("name", "") for m in r.json().get("models", [])]
    if not any(n == model or n.startswith(model + ":") for n in names):
        message = (
            f"\nERROR: Ollama model '{model}' was not found.\n"
            f"Pull it with:  ollama pull {model}\n"
            f"Installed models: {', '.join(names) or '(none)'}"
        )
        if require_model:
            raise SystemExit(message)
        log("WARNING: " + message.strip().replace("\n", "\n         "))


def summarize(transcript, ocr_text, model, host, max_chars, num_gpu=-1,
              retries=2, retry_delay=30):
    """Send the merged text to Ollama and return a bullet-point summary."""
    t = transcript.strip()[:max_chars]
    o = ocr_text.strip()[:max_chars]
    if not t and not o:
        return "- No speech or on-screen text could be extracted from this post."

    import requests

    options = {"temperature": 0.2}
    if num_gpu >= 0:
        options["num_gpu"] = num_gpu

    prompt = PROMPT_TEMPLATE.format(transcript=t or "(none)", ocr=o or "(none)")
    # A 5xx is usually Ollama failing to load the model for lack of RAM
    # (gemma4:e4b needs ~9 GB of 16), which clears once memory frees up.
    # A 404 (model not pulled) or a timeout won't improve, so only 5xx retries.
    for attempt in range(retries + 1):
        resp = requests.post(
            f"{host}/api/generate",
            json={
                "model": model,
                "prompt": prompt,
                "stream": False,
                # Thinking models (gemma4) otherwise spend ~4x the summary's
                # tokens reasoning first — minutes per job on CPU.
                "think": False,
                "options": options,
            },
            timeout=600,
        )
        if resp.status_code < 500 or attempt == retries:
            break
        log(f"    ! Ollama returned {resp.status_code}; "
            f"retrying {attempt + 1}/{retries} in {retry_delay}s...")
        if retry_delay > 0:
            time.sleep(retry_delay)
    resp.raise_for_status()
    summary = resp.json().get("response", "").strip()
    return summary or "- (The model returned an empty summary.)"


# --------------------------------------------------------------------------
# Shared pipeline: download -> text -> summary
# --------------------------------------------------------------------------

def process(url, temp_dir, whisper_model, ocr_reader,
            frame_interval, max_frames, diff_threshold, max_chars,
            ollama_model, ollama_host, ollama_num_gpu=-1,
            cookies=None, max_duration=None,
            ytdlp_retries=3, socket_timeout=30,
            download_attempts=1, retry_delay=0.0, caption_langs=("en",),
            media_paths=None):
    """Run the whole pipeline for one post and return a dict:

        summary, transcript, transcript_segments, ocr_text, media_paths, retries_used

    Caller owns the downloaded files (they are left on disk for cleanup).
    Pass media_paths to skip the download step (already fetched).
    Raises on download failure."""
    os.makedirs(temp_dir, exist_ok=True)
    retries_used = 0
    if not media_paths:
        try:
            media_paths, retries_used = run_with_retries(
                lambda: download_reel(
                    url, temp_dir,
                    retries=ytdlp_retries, socket_timeout=socket_timeout,
                    cookies=cookies, max_duration=max_duration,
                ),
                attempts=download_attempts, delay=retry_delay, label="download",
            )
        except Exception as exc:
            if not hasattr(exc, "_retries_used"):
                exc._retries_used = None
            raise
        log(f"    downloaded {len(media_paths)} file(s)")

    all_transcripts, all_ocr, all_segments = [], [], []

    # YouTube: use existing captions if available, skipping Whisper entirely.
    captions = ""
    if detect_platform(url) == "youtube":
        captions = fetch_captions(
            url, temp_dir, langs=caption_langs, timeout=socket_timeout,
        )
        if captions:
            all_transcripts.append(captions)

    for path in media_paths:
        if not captions and not is_image(path):
            t, segments = transcribe_with_evidence(whisper_model, path)
            if t:
                all_transcripts.append(t)
                all_segments.extend({"media_index": len(all_transcripts) - 1, **s}
                                    for s in segments)

        o = extract_media_text(
            path, ocr_reader, frame_interval, max_frames, diff_threshold,
        )
        if o:
            all_ocr.append(o)

    transcript = " ".join(all_transcripts)
    ocr_text   = "\n---\n".join(all_ocr)
    log(f"    transcript: {len(transcript)} chars | "
        f"on-screen text: {len(ocr_text)} chars")

    summary = summarize(
        transcript, ocr_text, ollama_model, ollama_host, max_chars, ollama_num_gpu,
    )
    return {
        "summary": summary,
        "transcript": transcript,
        "transcript_segments": all_segments,
        "ocr_text": ocr_text,
        "media_paths": media_paths,
        "retries_used": retries_used,
    }
