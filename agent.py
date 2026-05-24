# agent.py — Core agent logic

import os, json, uuid, time, logging, threading
from pathlib import Path
from datetime import datetime
from linkedin_api import Linkedin
from playwright.sync_api import sync_playwright



logger = logging.getLogger(__name__)

BASE_DIR      = Path(__file__).parent
DOWNLOADS_DIR = BASE_DIR / "downloads"
DATA_DIR      = BASE_DIR / "data"
LINKS_FILE    = BASE_DIR / "links.txt"
COOKIES_FILE  = BASE_DIR / "cookies.txt"
VIDEOS_FILE   = DATA_DIR / "videos.json"
POSTS_FILE    = DATA_DIR / "posts.json"
QUEUE_FILE    = DATA_DIR / "queue.json"
LI_COOKIES    = DATA_DIR / "li_cookies.json"

DOWNLOADS_DIR.mkdir(exist_ok=True)
DATA_DIR.mkdir(exist_ok=True)

_lock = threading.Lock()
from dotenv import load_dotenv


# ── JSON helpers ───────────────────────────────────────────────────────────────
def load_json(path: Path, default):
    try:
        if path.exists():
            return json.loads(path.read_text())
    except Exception:
        pass
    return default

def save_json(path: Path, data):
    path.write_text(json.dumps(data, indent=2, default=str))


# ── Video store ────────────────────────────────────────────────────────────────
def get_videos() -> list:
    videos = load_json(VIDEOS_FILE, [])
    # Also pull from links.txt if present
    if LINKS_FILE.exists():
        existing_urls = {v["url"] for v in videos}
        for line in LINKS_FILE.read_text().splitlines():
            url = line.strip()
            if url and url.startswith("http") and url not in existing_urls:
                videos.append(_new_video_entry(url))
                existing_urls.add(url)
        save_json(VIDEOS_FILE, videos)
    return videos

def save_videos(videos: list):
    save_json(VIDEOS_FILE, videos)

def _new_video_entry(url: str) -> dict:
    return {
        "id":         str(uuid.uuid4())[:8],
        "url":        url,
        "title":      "",
        "transcript": "",
        "duration":   0,
        "status":     "pending",   # pending | processing | ready | error
        "error":      "",
        "scores": {
            "creativity":  0,
            "newness":     0,
            "se_useful":   0,
            "total":       0,
            "reasoning":   ""
        },
        "added_at":   datetime.now().isoformat(),
        "processed_at": ""
    }

def add_video(url: str) -> dict:
    with _lock:
        videos = get_videos()
        existing = next((v for v in videos if v["url"] == url), None)
        if existing:
            return existing
        entry = _new_video_entry(url)
        videos.append(entry)
        save_videos(videos)
        return entry

def remove_video(vid_id: str):
    with _lock:
        videos = get_videos()
        videos = [v for v in videos if v["id"] != vid_id]
        save_videos(videos)

def get_video_by_id(vid_id: str) -> dict | None:
    return next((v for v in get_videos() if v["id"] == vid_id), None)

def update_video(vid_id: str, **kwargs):
    with _lock:
        videos = get_videos()
        for v in videos:
            if v["id"] == vid_id:
                v.update(kwargs)
                break
        save_videos(videos)


# ── Post store ─────────────────────────────────────────────────────────────────
def get_posts() -> list:
    return load_json(POSTS_FILE, [])

def save_posts(posts: list):
    save_json(POSTS_FILE, posts)

def add_post(post: dict):
    with _lock:
        posts = get_posts()
        posts.insert(0, post)
        save_json(POSTS_FILE, posts)


# ── Queue store ────────────────────────────────────────────────────────────────
def get_queue() -> list:
    return load_json(QUEUE_FILE, [])

def save_queue(queue: list):
    save_json(QUEUE_FILE, queue)


# ── Whisper transcription (free, local, no API key) ───────────────────────────
# Model sizes: tiny | base | small | medium | large-v3
# tiny   — fastest, lowest accuracy  (~75MB,  good for testing)
# base   — fast, decent accuracy     (~145MB, good for short clips)
# small  — balanced                  (~480MB, recommended default)
# medium — better accuracy           (~1.5GB, if you have RAM)
# large-v3 — best accuracy           (~3GB,   if you have GPU)
WHISPER_MODEL_SIZE = os.getenv("WHISPER_MODEL", "small")

_whisper_model = None
_whisper_lock  = threading.Lock()

def get_whisper_model():
    """Load Whisper model once, reuse across calls."""
    global _whisper_model
    with _whisper_lock:
        if _whisper_model is None:
            from faster_whisper import WhisperModel
            logger.info(f"Loading Whisper model '{WHISPER_MODEL_SIZE}'... (first run downloads it)")
            _whisper_model = WhisperModel(
                WHISPER_MODEL_SIZE,
                device="cpu",           # use "cuda" if you have an NVIDIA GPU
                compute_type="int8",    # int8 = fast + low RAM on CPU
            )
            logger.info("Whisper model loaded.")
    return _whisper_model


def transcribe_with_whisper(audio_path: Path, vid_id: str) -> str:
    """Transcribe audio file using faster-whisper locally. Returns transcript text."""
    logger.info(f"[{vid_id}] Transcribing with Whisper ({WHISPER_MODEL_SIZE})...")
    model = get_whisper_model()
    segments, info = model.transcribe(
        str(audio_path),
        beam_size=5,
        language=None,      # auto-detect language
        vad_filter=True,    # skip silent segments
    )
    logger.info(f"[{vid_id}] Detected language: {info.language} (prob {info.language_probability:.2f})")
    transcript = " ".join(seg.text.strip() for seg in segments)
    return transcript.strip()


# ── Step 1: Download + Transcribe ──────────────────────────────────────────────
def download_and_transcribe(vid_id: str) -> bool:
    """Download audio + transcribe. Updates video entry in place."""
    import yt_dlp

    video = get_video_by_id(vid_id)
    if not video:
        return False

    update_video(vid_id, status="processing", error="")
    audio_path = None

    try:
        # Download — no ffmpeg required.
        # Request best native audio format (m4a/mp4/webm).
        # AssemblyAI accepts all these directly without any conversion.
        out_tpl = str(DOWNLOADS_DIR / f"{vid_id}.%(ext)s")
        ydl_opts = {
            "format":      "bestaudio[ext=m4a]/bestaudio[ext=aac]/bestaudio/best",
            "outtmpl":     out_tpl,
            "quiet":       True,
            "no_warnings": True,
            # NO postprocessors — avoids ffmpeg requirement entirely
        }
        if COOKIES_FILE.exists():
            ydl_opts["cookiefile"] = str(COOKIES_FILE)

        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(video["url"], download=True)
            title    = info.get("title", "Instagram Video")
            duration = info.get("duration", 0)

        # Find whatever file was downloaded (m4a, mp4, webm, etc.)
        audio_path = None
        for ext in ("m4a", "aac", "mp4", "webm", "mp3", "ogg"):
            candidate = DOWNLOADS_DIR / f"{vid_id}.{ext}"
            if candidate.exists():
                audio_path = candidate
                break
        if not audio_path:
            for f in DOWNLOADS_DIR.glob(f"{vid_id}.*"):
                audio_path = f
                break

        if not audio_path or not audio_path.exists():
            raise FileNotFoundError("Audio file not found after download")

        update_video(vid_id, title=title, duration=duration)

        # Transcribe — using faster-whisper (free, fully local, no API key needed)
        transcript = transcribe_with_whisper(audio_path, vid_id)
        update_video(vid_id,
            transcript=transcript,
            status="ready",
            processed_at=datetime.now().isoformat()
        )
        logger.info(f"[{vid_id}] Transcribed: {len(transcript.split())} words")
        return True

    except Exception as e:
        logger.error(f"[{vid_id}] Download/transcribe failed: {e}")
        update_video(vid_id, status="error", error=str(e))
        return False

    finally:
        if audio_path and audio_path.exists():
            try: audio_path.unlink()
            except: pass


# ── LLM helper — Ollama (free, local) with Anthropic API fallback ─────────────
# Default model: llama3.1 — good balance of quality and speed.
# Other good options: gemma3, mistral, phi3, qwen2.5
# Install Ollama from https://ollama.com, then run: ollama pull llama3.1
LLM_MODEL = os.getenv("OLLAMA_MODEL", "llama3.1")

def llm_call(prompt: str, max_tokens: int = 1000) -> str:
    """
    Call LLM for text generation.
    Priority:
      1. Ollama (local, free) — if Ollama is running
      2. Anthropic Claude (API key) — fallback if ANTHROPIC_API_KEY is set
    """
    # Try Ollama first
    try:
        import ollama
        response = ollama.chat(
            model=LLM_MODEL,
            messages=[{"role": "user", "content": prompt}],
            options={"num_predict": max_tokens, "temperature": 0.7},
        )
        return response["message"]["content"].strip()
    except Exception as e:
        logger.warning(f"Ollama failed ({e}), trying Anthropic fallback...")

    # Fallback: Anthropic API
    api_key = os.getenv("ANTHROPIC_API_KEY", "").strip()
    if api_key:
        try:
            import anthropic
            client = anthropic.Anthropic(api_key=api_key)
            msg = client.messages.create(
                model="claude-sonnet-4-20250514",
                max_tokens=max_tokens,
                messages=[{"role": "user", "content": prompt}]
            )
            return msg.content[0].text.strip()
        except Exception as e2:
            logger.error(f"Anthropic fallback also failed: {e2}")
            raise

    raise RuntimeError(
        "No LLM available. Either:\n"
        "  1. Install Ollama (https://ollama.com) and run: ollama pull llama3.1\n"
        "  2. Set ANTHROPIC_API_KEY in your .env file"
    )


# ── Step 2: Score video ────────────────────────────────────────────────────────
def score_video(vid_id: str) -> dict:
    """Score video on creativity, newness, SE usefulness using local LLM."""
    video = get_video_by_id(vid_id)
    if not video or not video.get("transcript"):
        return {}

    prompt = f"""You are evaluating a video transcript for a LinkedIn content pipeline targeting software engineers.

Score the following transcript on 3 criteria, each from 0 to 10:

1. creativity (0-10): How novel, surprising, or thought-provoking is the idea? High score = not the same old advice.
2. newness (0-10): How fresh/current is this topic? Is it about emerging tech, recent trends, or a fresh perspective? Low score = overdone/cliche.
3. se_useful (0-10): How practically valuable is this for a software engineer in their day-to-day career or growth?

Video title: {video.get('title', 'Unknown')}

Transcript (first 2000 chars):
{video.get('transcript', '')[:2000]}

Respond ONLY with valid JSON and nothing else. No markdown, no explanation, just the JSON object:
{{"creativity": 7, "newness": 6, "se_useful": 8, "reasoning": "example reasoning here"}}"""

    raw = llm_call(prompt, max_tokens=300)
    raw = raw.replace("```json", "").replace("```", "").strip()
    # Extract JSON if wrapped in extra text
    import re
    match = re.search(r'\{.*\}', raw, re.DOTALL)
    if match:
        raw = match.group(0)
    scores = json.loads(raw)
    scores["total"] = round(
        scores.get("creativity", 0) * 0.35 +
        scores.get("newness", 0)    * 0.30 +
        scores.get("se_useful", 0)  * 0.35,
        2
    )

    update_video(vid_id, scores=scores)
    logger.info(f"[{vid_id}] Scored: {scores}")
    return scores
def correct_grammar(post_text: str) -> str:
    """Fix grammar mistakes in generated post."""
    prompt = f"""Fix all grammar, spelling, and punctuation mistakes in the following LinkedIn post.
Keep the original meaning, tone, structure, emojis, hashtags, and formatting exactly the same.
Only fix errors — do not rewrite or change anything else.

Post:
{post_text}

Return ONLY the corrected post text, nothing else."""
    
    return llm_call(prompt, max_tokens=1000)

# ── Step 3: Generate LinkedIn post ────────────────────────────────────────────
def generate_post(video_ids: list[str], post_type: str = "blended") -> str:
    """
    Generate a LinkedIn post from 1 or 2 videos.
    post_type: 'single' | 'blended'
    """
    videos = [get_video_by_id(vid) for vid in video_ids if get_video_by_id(vid)]
    if not videos:
        raise ValueError("No valid videos found")

    if post_type == "single" or len(videos) == 1:
        v = videos[0]
        prompt = f"""You are a LinkedIn content expert writing for a software engineer audience.

Based on this video transcript, write an engaging LinkedIn post with key insights.

Video: {v.get('title', 'Video')}
Transcript: {v.get('transcript', '')[:3000]}

Requirements:
- Hook: 1-2 punchy lines that grab attention (no "I watched a video about...")
- 3-5 bullet insights using 🔹 emoji, bold the key point then explain in 1 sentence
- End with a thought-provoking question or CTA for software engineers
- 3-5 relevant hashtags
- 150-250 words total
- Sound like a smart practitioner sharing genuine insight, NOT a content bot
- End with a new line: "🤖 Generated by my AI agent using open-source models for free"


Return ONLY the post text."""

    else:
        v1, v2 = videos[0], videos[1]
        prompt = f"""You are a LinkedIn content expert writing for a software engineer audience.

You have insights from TWO different videos. Your job is to BLEND them into ONE original post that:
- Feels like an original observation, NOT "I watched two videos..."
- Finds a connecting thread or tension between both ideas
- Creates something MORE insightful than either video alone
- Does NOT look copied or aggregated

Video 1: {v1.get('title', 'Video 1')}
Transcript 1: {v1.get('transcript', '')[:1500]}

Video 2: {v2.get('title', 'Video 2')}
Transcript 2: {v2.get('transcript', '')[:1500]}

Requirements:
- Hook: 1-2 punchy lines revealing the blended insight
- 3-5 bullet points using 🔹 emoji synthesizing both ideas
- End with a thought-provoking question for software engineers
- 3-5 relevant hashtags
- 150-250 words total
- Sound like original thinking from a senior engineer

Return ONLY the post text."""

    #return llm_call(prompt, max_tokens=1000)
    post = llm_call(prompt, max_tokens=1000)
    return correct_grammar(post)


# ── Step 4: LinkedIn Selenium poster ─────────────────────────────────────────
from playwright.sync_api import sync_playwright
from dotenv import load_dotenv
import os
import requests
load_dotenv()

def post_to_linkedin(post_text: str) -> dict:
    token      = os.getenv("LINKEDIN_ACCESS_TOKEN")
    author_urn = os.getenv("LINKEDIN_URN")  # urn:li:person:RLTGealmIv

    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "X-Restli-Protocol-Version": "2.0.0",
        "LinkedIn-Version": "202304"
    }

    payload = {
        "author": author_urn,
        "lifecycleState": "PUBLISHED",
        "specificContent": {
            "com.linkedin.ugc.ShareContent": {
                "shareCommentary": {"text": post_text},
                "shareMediaCategory": "NONE"
            }
        },
        "visibility": {
            "com.linkedin.ugc.MemberNetworkVisibility": "PUBLIC"
        }
    }

    res = requests.post(
        "https://api.linkedin.com/v2/ugcPosts",
        headers=headers,
        json=payload
    )    
    if res.status_code == 201:
        post_id = res.headers.get("x-restli-id", "unknown")
        logger.info(f"✅ LinkedIn post published. ID: {post_id}")
        return {"status": "success", "post_id": post_id}
    else:
        raise Exception(f"LinkedIn post failed: {res.status_code} - {res.text}")



def get_my_urn() -> str:
    """Run once to get URN — save to .env as LINKEDIN_URN"""
    token = os.getenv("LINKEDIN_ACCESS_TOKEN")
    res = requests.get(
        "https://api.linkedin.com/v2/userinfo",
        headers={"Authorization": f"Bearer {token}"}
    )
    if res.status_code != 200:
        raise Exception(f"Failed: {res.status_code} - {res.text}")
    urn = f"urn:li:person:{res.json()['sub']}"
    logger.info(f"Your URN: {urn}")
    return urn

# ── Weekend scheduler logic ────────────────────────────────────────────────────
def prepare_weekend_queue():
    """
    Score all ready videos, pick top 6, create 3 pairs, generate 3 posts.
    Called every Monday 2am by scheduler.
    """
    logger.info("Preparing weekend queue...")
    videos = get_videos()

    # Process any pending videos first
    for v in videos:
        if v["status"] == "pending":
            download_and_transcribe(v["id"])

    # Re-load after processing
    videos = get_videos()
    ready  = [v for v in videos if v["status"] == "ready" and v.get("transcript")]

    # Score unscored videos
    for v in ready:
        if v["scores"]["total"] == 0:
            try: score_video(v["id"])
            except Exception as e: logger.error(f"Scoring {v['id']}: {e}")

    # Re-load and sort by total score
    videos = get_videos()
    ready  = sorted(
        [v for v in videos if v["status"] == "ready"],
        key=lambda x: x["scores"]["total"],
        reverse=True
    )
    top6 = ready[:6]

    if len(top6) < 2:
        logger.warning("Not enough videos to create pairs")
        return

    # Create 3 unique pairs from top 6
    pairs = []
    used  = set()
    for i in range(len(top6)):
        for j in range(i+1, len(top6)):
            key = tuple(sorted([top6[i]["id"], top6[j]["id"]]))
            if key not in used and len(pairs) < 3:
                pairs.append((top6[i], top6[j]))
                used.add(key)

    # Schedule: Fri 9am, Sat 10am, Sun 11am
    from datetime import date, timedelta
    today   = date.today()
    # Find next Friday
   # days_to_fri = (4 - today.weekday()) % 7
   # if days_to_fri == 0: days_to_fri = 7
    friday  = today #+ timedelta(days=days_to_fri)
    times   = [
        (friday, "Friday")
        # (friday + timedelta(days=1), 10, 0, "Saturday"),
        # (friday + timedelta(days=2), 11, 0, "Sunday"),
    ]

    queue = []
    for idx, (v1, v2) in enumerate(pairs):
        if idx >= len(times): break
        day, hour, minute, day_name = times[idx]

        logger.info(f"Generating blended post for {v1['title'][:30]} + {v2['title'][:30]}...")
        try:
            post_text = generate_post([v1["id"], v2["id"]], "blended")
        except Exception as e:
            logger.error(f"Post generation failed: {e}")
            continue

        scheduled_dt = datetime(day.year, day.month, day.day, hour, minute)
        item = {
            "id":           str(uuid.uuid4())[:8],
            "video_ids":    [v1["id"], v2["id"]],
            "video_titles": [v1.get("title",""), v2.get("title","")],
            "post_text":    post_text,
            "scheduled_for":scheduled_dt.isoformat(),
            "day_label":    day_name,
            "status":       "scheduled",   # scheduled | posted | failed | skipped
            "posted_at":    "",
            "error":        "",
        }
        queue.append(item)
        logger.info(f"Queued for {day_name}: post {item['id']}")

    save_queue(queue)
    logger.info(f"Weekend queue ready: {len(queue)} posts scheduled")
    return queue


def execute_scheduled_posts():
    """
    Called every 15 minutes by scheduler. Posts any queue items whose time has come.
    """
    queue = get_queue()
    now   = datetime.now()
    updated = False

    for item in queue:
        if item["status"] != "scheduled":
            continue
        sched = datetime.fromisoformat(item["scheduled_for"])
        if now >= sched:
            logger.info(f"Posting scheduled item {item['id']} ({item['day_label']})")
            try:
                post_to_linkedin(item["post_text"])
                item["status"]    = "posted"
                item["posted_at"] = now.isoformat()
                add_post({
                    "id":          item["id"],
                    "post_text":   item["post_text"],
                    "video_ids":   item["video_ids"],
                    "video_titles":item["video_titles"],
                    "posted_at":   now.isoformat(),
                    "type":        "scheduled",
                    "status":      "posted",
                })
            except Exception as e:
                item["status"] = "failed"
                item["error"]  = str(e)
                logger.error(f"Failed to post {item['id']}: {e}")
            updated = True

    if updated:
        save_queue(queue)
