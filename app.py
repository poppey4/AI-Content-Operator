# app.py — InstaScheduler Web Server

import os, json, uuid, logging, threading
from pathlib import Path
from flask import Flask, jsonify, request, Response
from flask_cors import CORS

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

import agent as ag

app = Flask(__name__)
CORS(app)
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)

# ── Background jobs ────────────────────────────────────────────────────────────
_jobs: dict = {}
_jobs_lock = threading.Lock()

def _run_bg(job_id, fn, *args):
    try:
        result = fn(*args)
        with _jobs_lock:
            _jobs[job_id]["status"] = "done"
            _jobs[job_id]["result"] = result
    except Exception as e:
        with _jobs_lock:
            _jobs[job_id]["status"] = "error"
            _jobs[job_id]["error"]  = str(e)

def start_job(fn, *args) -> str:
    job_id = str(uuid.uuid4())[:8]
    with _jobs_lock:
        _jobs[job_id] = {"status": "running", "result": None, "error": None}
    t = threading.Thread(target=_run_bg, args=(job_id, fn) + args, daemon=True)
    t.start()
    return job_id

# ── Scheduler setup ────────────────────────────────────────────────────────────
def init_scheduler():
    try:
        from apscheduler.schedulers.background import BackgroundScheduler
        scheduler = BackgroundScheduler()
        # Prepare queue every Monday at 2am
        scheduler.add_job(ag.prepare_weekend_queue, "cron", day_of_week="mon", hour=2, minute=0)
        # Check and execute queue every 15 minutes
        scheduler.add_job(ag.execute_scheduled_posts, "interval", minutes=15)
        scheduler.start()
        logger.info("Scheduler started")
        return scheduler
    except Exception as e:
        logger.error(f"Scheduler init failed: {e}")
        return None

scheduler = init_scheduler()

# ── API Routes ─────────────────────────────────────────────────────────────────

@app.route("/api/health")
def health():
    # Check if Ollama is reachable
    ollama_ok = False
    ollama_model = os.getenv("OLLAMA_MODEL", "llama3.1")
    try:
        import ollama as _ol
        _ol.list()   # ping the local server
        ollama_ok = True
    except Exception:
        pass

    return jsonify({
        "status":         "ok",
        "whisper":        True,
        "ollama":         ollama_ok,
        "ollama_model":   ollama_model,
        "anthropic_key":  bool(os.getenv("ANTHROPIC_API_KEY","").strip()),
        "linkedin_email": bool(os.getenv("LINKEDIN_EMAIL","").strip()),
        "linkedin_pass":  bool(os.getenv("LINKEDIN_PASSWORD","").strip()),
        "cookies_file":   (ag.BASE_DIR / "cookies.txt").exists(),
        "whisper_model":  os.getenv("WHISPER_MODEL","small"),
    })

# ── Video management ──────────────────────────────────────────────────────────

@app.route("/api/videos", methods=["GET"])
def get_videos():
    return jsonify(ag.get_videos())

@app.route("/api/videos", methods=["POST"])
def add_video():
    data = request.get_json() or {}
    url  = (data.get("url") or "").strip()
    if not url:
        return jsonify({"error": "URL required"}), 400
    # if "instagram.com" not in url and "instagr.am" not in url:
    #     return jsonify({"error": "Must be an Instagram URL"}), 400
    videos = ag.get_videos()
    if len(videos) >= 10:
        return jsonify({"error": "Maximum 10 videos. Remove one first."}), 400
    entry = ag.add_video(url)
    return jsonify(entry)

@app.route("/api/videos/<vid_id>", methods=["DELETE"])
def delete_video(vid_id):
    ag.remove_video(vid_id)
    return jsonify({"ok": True})

@app.route("/api/videos/<vid_id>/process", methods=["POST"])
def process_video(vid_id):
    """Download + transcribe + score a video."""
    video = ag.get_video_by_id(vid_id)
    if not video:
        return jsonify({"error": "Video not found"}), 404

    def _process():
        ok = ag.download_and_transcribe(vid_id)
        if ok:
            ag.score_video(vid_id)
        return ag.get_video_by_id(vid_id)

    job_id = start_job(_process)
    return jsonify({"job_id": job_id})

@app.route("/api/videos/process-all", methods=["POST"])
def process_all():
    """Process all pending videos."""
    def _all():
        videos = ag.get_videos()
        for v in videos:
            if v["status"] in ("pending", "error"):
                ok = ag.download_and_transcribe(v["id"])
                if ok:
                    ag.score_video(v["id"])
        return ag.get_videos()
    job_id = start_job(_all)
    return jsonify({"job_id": job_id})

# ── Manual post routes ─────────────────────────────────────────────────────────

@app.route("/api/manual/generate", methods=["POST"])
def manual_generate():
    """Generate a post from 1 or 2 video IDs. Returns generated text."""
    data      = request.get_json() or {}
    video_ids = data.get("video_ids", [])
    if not video_ids or len(video_ids) > 2:
        return jsonify({"error": "Provide 1 or 2 video IDs"}), 400

    # Validate they have transcripts
    for vid in video_ids:
        v = ag.get_video_by_id(vid)
        if not v:
            return jsonify({"error": f"Video {vid} not found"}), 404
        if not v.get("transcript"):
            return jsonify({"error": f"Video '{v.get('title', vid)}' not transcribed yet. Process it first."}), 400

    post_type = "single" if len(video_ids) == 1 else "blended"

    def _gen():
        return ag.generate_post(video_ids, post_type)

    job_id = start_job(_gen)
    return jsonify({"job_id": job_id})

@app.route("/api/manual/post", methods=["POST"])
def manual_post():
    """Post a text directly to LinkedIn now."""
    data      = request.get_json() or {}
    post_text = (data.get("post_text") or "").strip()
    video_ids = data.get("video_ids", [])
    if not post_text:
        return jsonify({"error": "post_text required"}), 400

    def _post():
        ag.post_to_linkedin(post_text)
        from datetime import datetime
        ag.add_post({
            "id":          str(uuid.uuid4())[:8],
            "post_text":   post_text,
            "video_ids":   video_ids,
            "video_titles":[ag.get_video_by_id(v).get("title","") for v in video_ids if ag.get_video_by_id(v)],
            "posted_at":   datetime.now().isoformat(),
            "type":        "manual",
            "status":      "posted",
        })
        return {"ok": True}

    job_id = start_job(_post)
    return jsonify({"job_id": job_id})

# ── Weekend queue routes ───────────────────────────────────────────────────────

@app.route("/api/queue", methods=["GET"])
def get_queue():
    return jsonify(ag.get_queue())

@app.route("/api/queue/prepare", methods=["POST"])
def prepare_queue():
    """Manually trigger weekend queue preparation."""
    job_id = start_job(ag.prepare_weekend_queue)
    return jsonify({"job_id": job_id})

@app.route("/api/queue/<item_id>/post-now", methods=["POST"])
def post_queue_item_now(item_id):
    """Force-post a queued item immediately."""
    queue = ag.get_queue()
    item  = next((q for q in queue if q["id"] == item_id), None)
    if not item:
        return jsonify({"error": "Queue item not found"}), 404

    def _force():
        from datetime import datetime
        ag.post_to_linkedin(item["post_text"])
        for q in queue:
            if q["id"] == item_id:
                q["status"]    = "posted"
                q["posted_at"] = datetime.now().isoformat()
        ag.save_queue(queue)
        ag.add_post({
            "id":          item["id"],
            "post_text":   item["post_text"],
            "video_ids":   item["video_ids"],
            "video_titles":item["video_titles"],
            "posted_at":   datetime.now().isoformat(),
            "type":        "forced",
            "status":      "posted",
        })
        return {"ok": True}

    job_id = start_job(_force)
    return jsonify({"job_id": job_id})

@app.route("/api/queue/<item_id>", methods=["DELETE"])
def delete_queue_item(item_id):
    queue = [q for q in ag.get_queue() if q["id"] != item_id]
    ag.save_queue(queue)
    return jsonify({"ok": True})

# ── Post history ───────────────────────────────────────────────────────────────

@app.route("/api/posts", methods=["GET"])
def get_posts():
    return jsonify(ag.get_posts())

# ── Job status ─────────────────────────────────────────────────────────────────

@app.route("/api/jobs/<job_id>")
def job_status(job_id):
    with _jobs_lock:
        job = _jobs.get(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404
    return jsonify(job)

# ── Serve UI ───────────────────────────────────────────────────────────────────

@app.route("/")
def index():
    return Response(HTML, mimetype="text/html")


HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1.0"/>
<title>InstaScheduler</title>
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500&display=swap" rel="stylesheet"/>
<style>
:root{
  --bg:#09090f;--surface:#111118;--surface2:#18181f;--surface3:#1e1e28;
  --border:#252530;--border2:#2e2e3d;
  --accent:#7c6fe0;--a2:#a78bfa;--a3:#34d399;--a4:#f472b6;--a5:#fb923c;
  --text:#e2e2f0;--muted:#6b6b80;--muted2:#9090a8;--bright:#f0f0ff;
  --red:#f87171;--warn:#fbbf24;
  --sans:'Inter',sans-serif;--mono:'JetBrains Mono',monospace;
}
*{box-sizing:border-box;margin:0;padding:0;}
body{background:var(--bg);color:var(--text);font-family:var(--sans);min-height:100vh;display:flex;}

/* Layout */
.sidebar{width:220px;min-height:100vh;background:var(--surface);border-right:1px solid var(--border);padding:1.5rem 1rem;display:flex;flex-direction:column;gap:0.3rem;flex-shrink:0;}
.sidebar-logo{display:flex;align-items:center;gap:0.5rem;padding:0.5rem 0.5rem 1.2rem;border-bottom:1px solid var(--border);margin-bottom:0.5rem;}
.sidebar-logo .li{width:32px;height:32px;border-radius:8px;background:linear-gradient(135deg,#f09433,#dc2743,#bc1888);display:flex;align-items:center;justify-content:center;font-size:1rem;}
.sidebar-logo span{font-weight:700;font-size:1rem;color:var(--bright);}
.nav-item{display:flex;align-items:center;gap:0.6rem;padding:0.55rem 0.7rem;border-radius:8px;cursor:pointer;font-size:0.83rem;color:var(--muted2);transition:all 0.15s;border:none;background:none;width:100%;text-align:left;}
.nav-item:hover{background:var(--surface2);color:var(--text);}
.nav-item.active{background:rgba(124,111,224,0.12);color:var(--a2);}
.nav-item .ni{font-size:1rem;width:18px;text-align:center;}
.sidebar-spacer{flex:1;}
.config-section{border-top:1px solid var(--border);padding-top:0.8rem;margin-top:0.5rem;}
.config-row{display:flex;align-items:center;gap:6px;font-size:0.68rem;color:var(--muted);padding:2px 0;}
.dot{width:6px;height:6px;border-radius:50%;flex-shrink:0;}
.dok{background:var(--a3);}
.dwarn{background:var(--warn);}
.derr{background:var(--red);}

.main{flex:1;overflow-y:auto;padding:2rem;}
.page{display:none;max-width:960px;}
.page.active{display:block;}

/* Page header */
.ph{margin-bottom:1.8rem;}
.ph h2{font-size:1.4rem;font-weight:700;color:var(--bright);letter-spacing:-0.02em;}
.ph p{font-size:0.83rem;color:var(--muted2);margin-top:0.3rem;}

/* Cards */
.card{background:var(--surface);border:1px solid var(--border);border-radius:14px;padding:1.5rem;margin-bottom:1.2rem;}
.card-sm{padding:1rem 1.2rem;}
.card-title{font-size:0.65rem;font-weight:600;letter-spacing:0.13em;text-transform:uppercase;color:var(--muted);margin-bottom:1rem;}
.row{display:flex;gap:0.75rem;flex-wrap:wrap;align-items:center;}

/* Input */
.inp{background:var(--surface2);border:1px solid var(--border2);color:var(--bright);font-family:var(--mono);font-size:0.82rem;padding:0.6rem 0.85rem;border-radius:8px;outline:none;transition:border-color 0.2s;}
.inp:focus{border-color:var(--accent);}
.inp::placeholder{color:var(--muted);}
.inp-full{width:100%;}
.textarea{resize:vertical;min-height:160px;line-height:1.6;font-size:0.83rem;}

/* Buttons */
.btn{padding:0.55rem 1.1rem;border-radius:8px;font-family:var(--sans);font-size:0.82rem;font-weight:500;cursor:pointer;border:none;transition:all 0.18s;white-space:nowrap;}
.btn-primary{background:linear-gradient(135deg,var(--accent),var(--a4));color:#fff;}
.btn-primary:hover:not(:disabled){opacity:0.85;transform:translateY(-1px);}
.btn-secondary{background:var(--surface2);border:1px solid var(--border2);color:var(--muted2);}
.btn-secondary:hover:not(:disabled){border-color:var(--accent);color:var(--a2);}
.btn-success{background:rgba(52,211,153,0.1);border:1px solid rgba(52,211,153,0.25);color:var(--a3);}
.btn-success:hover:not(:disabled){background:rgba(52,211,153,0.18);}
.btn-danger{background:rgba(248,113,113,0.08);border:1px solid rgba(248,113,113,0.2);color:var(--red);}
.btn-danger:hover:not(:disabled){background:rgba(248,113,113,0.15);}
.btn-warn{background:rgba(251,191,36,0.08);border:1px solid rgba(251,191,36,0.2);color:var(--warn);}
.btn:disabled{opacity:0.35;cursor:not-allowed;}
.btn-sm{padding:0.3rem 0.7rem;font-size:0.72rem;}
.btn-xs{padding:0.2rem 0.5rem;font-size:0.65rem;}

/* Video list */
.video-grid{display:flex;flex-direction:column;gap:0.75rem;}
.video-card{background:var(--surface2);border:1px solid var(--border);border-radius:10px;padding:0.9rem 1rem;display:flex;align-items:center;gap:0.8rem;}
.video-card.selected{border-color:var(--accent);background:rgba(124,111,224,0.06);}
.vc-sel{width:18px;height:18px;border-radius:4px;border:1.5px solid var(--border2);display:flex;align-items:center;justify-content:center;cursor:pointer;flex-shrink:0;font-size:0.7rem;transition:all 0.15s;}
.vc-sel.checked{background:var(--accent);border-color:var(--accent);color:#fff;}
.vc-info{flex:1;min-width:0;}
.vc-title{font-size:0.83rem;font-weight:500;color:var(--bright);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}
.vc-url{font-size:0.68rem;color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;font-family:var(--mono);}
.vc-status{display:flex;align-items:center;gap:0.4rem;margin-top:3px;}
.status-badge{font-size:0.62rem;padding:0.15rem 0.5rem;border-radius:20px;font-weight:500;}
.sb-pending{background:rgba(251,191,36,0.1);color:var(--warn);border:1px solid rgba(251,191,36,0.2);}
.sb-processing{background:rgba(124,111,224,0.1);color:var(--a2);border:1px solid rgba(124,111,224,0.2);}
.sb-ready{background:rgba(52,211,153,0.08);color:var(--a3);border:1px solid rgba(52,211,153,0.2);}
.sb-error{background:rgba(248,113,113,0.08);color:var(--red);border:1px solid rgba(248,113,113,0.2);}
.vc-scores{display:flex;gap:0.5rem;margin-left:auto;flex-shrink:0;}
.score-box{text-align:center;padding:0.25rem 0.5rem;border-radius:6px;background:var(--surface3);border:1px solid var(--border);}
.score-box .sv{font-size:0.88rem;font-weight:700;color:var(--a2);}
.score-box .sl{font-size:0.55rem;color:var(--muted);text-transform:uppercase;letter-spacing:0.08em;}
.score-total{background:rgba(124,111,224,0.1);border-color:rgba(124,111,224,0.25);}
.score-total .sv{color:var(--accent);}
.vc-actions{display:flex;gap:0.4rem;flex-shrink:0;}

/* Queue items */
.queue-card{background:var(--surface2);border:1px solid var(--border);border-radius:10px;padding:1rem;margin-bottom:0.75rem;}
.qc-header{display:flex;align-items:center;justify-content:space-between;margin-bottom:0.6rem;}
.qc-day{font-size:0.75rem;font-weight:600;color:var(--a2);}
.qc-time{font-size:0.68rem;color:var(--muted);}
.qc-videos{font-size:0.7rem;color:var(--muted2);margin-bottom:0.6rem;}
.qc-preview{font-size:0.78rem;color:var(--text);line-height:1.5;border-left:2px solid var(--accent);padding-left:0.7rem;max-height:80px;overflow:hidden;position:relative;}
.qc-preview::after{content:'';position:absolute;bottom:0;left:0;right:0;height:24px;background:linear-gradient(transparent,var(--surface2));}
.qc-actions{display:flex;gap:0.4rem;margin-top:0.7rem;}
.status-scheduled{color:var(--a2);}
.status-posted{color:var(--a3);}
.status-failed{color:var(--red);}

/* Post history */
.post-card{background:var(--surface2);border:1px solid var(--border);border-radius:10px;padding:1rem;margin-bottom:0.75rem;}
.pc-header{display:flex;align-items:center;justify-content:space-between;margin-bottom:0.5rem;}
.pc-date{font-size:0.7rem;color:var(--muted);}
.pc-type{font-size:0.62rem;padding:0.15rem 0.5rem;border-radius:20px;border:1px solid var(--border2);color:var(--muted);}
.pc-text{font-size:0.8rem;color:var(--text);line-height:1.55;white-space:pre-wrap;}

/* Spinner */
.spin{width:14px;height:14px;border:2px solid var(--border2);border-top-color:var(--accent);border-radius:50%;animation:spin 0.7s linear infinite;display:inline-block;}
@keyframes spin{to{transform:rotate(360deg);}}

/* Modal overlay */
.modal-bg{position:fixed;inset:0;background:rgba(0,0,0,0.75);z-index:100;display:flex;align-items:center;justify-content:center;padding:1rem;}
.modal-bg.hidden{display:none;}
.modal{background:var(--surface);border:1px solid var(--border2);border-radius:16px;padding:1.8rem;max-width:560px;width:100%;max-height:90vh;overflow-y:auto;}
.modal h3{font-size:1rem;font-weight:600;color:var(--bright);margin-bottom:1rem;}
.modal-actions{display:flex;gap:0.6rem;justify-content:flex-end;margin-top:1.2rem;}

/* Toast */
.toast{position:fixed;bottom:1.5rem;right:1.5rem;padding:0.65rem 1rem;background:var(--surface2);border:1px solid var(--border2);border-radius:8px;font-size:0.78rem;z-index:200;transform:translateY(60px);opacity:0;transition:all 0.3s;max-width:280px;}
.toast.show{transform:translateY(0);opacity:1;}
.toast.tok{border-color:var(--a3);color:var(--a3);}
.toast.terr{border-color:var(--red);color:var(--red);}
.toast.tinfo{border-color:var(--accent);color:var(--a2);}

/* Stats row */
.stats-row{display:grid;grid-template-columns:repeat(4,1fr);gap:0.75rem;margin-bottom:1.5rem;}
.stat-box{background:var(--surface);border:1px solid var(--border);border-radius:10px;padding:1rem;text-align:center;}
.stat-box .sn{font-size:1.6rem;font-weight:700;color:var(--bright);}
.stat-box .sl{font-size:0.67rem;color:var(--muted);text-transform:uppercase;letter-spacing:0.1em;margin-top:2px;}

/* Alert */
.alert{padding:0.7rem 1rem;border-radius:8px;font-size:0.8rem;margin-bottom:1rem;}
.alert-warn{background:rgba(251,191,36,0.08);border:1px solid rgba(251,191,36,0.2);color:var(--warn);}
.alert-info{background:rgba(124,111,224,0.08);border:1px solid rgba(124,111,224,0.2);color:var(--a2);}
.alert-err{background:rgba(248,113,113,0.08);border:1px solid rgba(248,113,113,0.2);color:var(--red);}

.empty{text-align:center;padding:2.5rem;color:var(--muted);font-size:0.83rem;}
.empty .ei{font-size:2rem;margin-bottom:0.6rem;opacity:0.3;}

@media(max-width:700px){
  .sidebar{width:56px;}
  .sidebar-logo span,.nav-item span,.config-section{display:none;}
  .nav-item{justify-content:center;padding:0.6rem;}
  .stats-row{grid-template-columns:repeat(2,1fr);}
}
</style>
</head>
<body>

<!-- Sidebar -->
<nav class="sidebar">
  <div class="sidebar-logo">
    <div class="li">📸</div>
    <span>InstaScheduler</span>
  </div>
  <button class="nav-item active" onclick="showPage('dashboard')" id="nav-dashboard">
    <span class="ni">📊</span><span>Dashboard</span>
  </button>
  <button class="nav-item" onclick="showPage('videos')" id="nav-videos">
    <span class="ni">🎬</span><span>Videos</span>
  </button>
  <button class="nav-item" onclick="showPage('manual')" id="nav-manual">
    <span class="ni">✍️</span><span>Manual Post</span>
  </button>
  <button class="nav-item" onclick="showPage('queue')" id="nav-queue">
    <span class="ni">📅</span><span>Queue</span>
  </button>
  <button class="nav-item" onclick="showPage('history')" id="nav-history">
    <span class="ni">📜</span><span>History</span>
  </button>
  <div class="sidebar-spacer"></div>
  <div class="config-section">
    <div class="config-row"><span class="dot" id="dotAAI"></span>Whisper ✓</div>
    <div class="config-row"><span class="dot" id="dotAnt"></span>Anthropic</div>
    <div class="config-row"><span class="dot" id="dotLI"></span>LinkedIn</div>
  </div>
</nav>

<!-- Main content -->
<main class="main">

  <!-- DASHBOARD -->
  <div class="page active" id="page-dashboard">
    <div class="ph"><h2>Dashboard</h2><p>Overview of your LinkedIn automation pipeline</p></div>
    <div class="stats-row">
      <div class="stat-box"><div class="sn" id="stat-videos">0</div><div class="sl">Videos</div></div>
      <div class="stat-box"><div class="sn" id="stat-ready">0</div><div class="sl">Ready</div></div>
      <div class="stat-box"><div class="sn" id="stat-queued">0</div><div class="sl">Queued</div></div>
      <div class="stat-box"><div class="sn" id="stat-posted">0</div><div class="sl">Posted</div></div>
    </div>

    <div class="card">
      <div class="card-title">Weekend Schedule</div>
      <div id="nextSchedule">
        <div class="alert alert-info">No posts queued yet. Go to Videos → Process All, then Queue → Prepare Weekend.</div>
      </div>
    </div>

    <div class="card">
      <div class="card-title">Quick Actions</div>
      <div class="row">
        <button class="btn btn-primary" onclick="showPage('videos')">➕ Add Videos</button>
        <button class="btn btn-secondary" onclick="processAll()">⚙️ Process All Videos</button>
        <button class="btn btn-secondary" onclick="prepareQueue()">📅 Prepare Weekend Queue</button>
        <button class="btn btn-secondary" onclick="showPage('manual')">✍️ Manual Post Now</button>
      </div>
    </div>

    <div class="card" id="topVideosCard">
      <div class="card-title">Top Scored Videos</div>
      <div id="topVideosList"><div class="empty"><div class="ei">🎯</div>Process videos to see scores</div></div>
    </div>
  </div>

  <!-- VIDEOS -->
  <div class="page" id="page-videos">
    <div class="ph"><h2>Video Library</h2><p>Add up to 10 Instagram URLs. Process them to get transcripts + scores.</p></div>

    <div class="card">
      <div class="card-title">Add Video</div>
      <div class="row">
        <input class="inp" id="newUrl" style="flex:1;min-width:200px;" placeholder="https://www.instagram.com/reel/..."/>
        <button class="btn btn-primary" onclick="addVideo()">Add URL</button>
        <button class="btn btn-secondary" onclick="processAll()">⚙️ Process All</button>
      </div>
    </div>

    <div id="videosAlert"></div>
    <div class="video-grid" id="videoList">
      <div class="empty"><div class="ei">🎬</div>No videos yet. Add an Instagram URL above.</div>
    </div>
  </div>

  <!-- MANUAL POST -->
  <div class="page" id="page-manual">
    <div class="ph"><h2>Manual Post</h2><p>Select 1 or 2 videos → generate post → preview → post to LinkedIn now</p></div>

    <div class="alert alert-info" style="margin-bottom:1rem;">Select 1 video for a single post, or 2 videos for a blended post combining both insights.</div>

    <div class="card">
      <div class="card-title">Select Videos (max 2)</div>
      <div class="video-grid" id="manualVideoList">
        <div class="empty"><div class="ei">🎬</div>No processed videos yet.</div>
      </div>
      <div class="row" style="margin-top:1rem;">
        <button class="btn btn-primary" id="genPostBtn" onclick="generateManualPost()" disabled>✦ Generate Post</button>
        <span id="manualSelCount" style="font-size:0.78rem;color:var(--muted);">0 selected</span>
      </div>
    </div>

    <div class="card" id="manualPreviewCard" style="display:none;">
      <div class="card-title">Generated Post — Preview</div>
      <textarea class="inp inp-full textarea" id="manualPostText"></textarea>
      <div class="row" style="margin-top:1rem;">
        <button class="btn btn-success" onclick="postManualNow()">🚀 Post to LinkedIn Now</button>
        <button class="btn btn-secondary" onclick="regenerateManual()">↻ Regenerate</button>
        <button class="btn btn-secondary" onclick="copyManualPost()">📋 Copy</button>
      </div>
      <div id="manualPostStatus" style="margin-top:0.6rem;font-size:0.78rem;"></div>
    </div>
  </div>

  <!-- QUEUE -->
  <div class="page" id="page-queue">
    <div class="ph"><h2>Weekend Queue</h2><p>3 posts auto-scheduled for Fri 9am, Sat 10am, Sun 11am</p></div>
    <div class="row" style="margin-bottom:1.2rem;">
      <button class="btn btn-primary" onclick="prepareQueue()">🔄 Prepare Weekend Queue</button>
      <span style="font-size:0.75rem;color:var(--muted);">Picks top videos, creates 3 blended posts, schedules them</span>
    </div>
    <div id="queueJobStatus"></div>
    <div id="queueList"><div class="empty"><div class="ei">📅</div>No posts queued. Click Prepare Weekend Queue.</div></div>
  </div>

  <!-- HISTORY -->
  <div class="page" id="page-history">
    <div class="ph"><h2>Post History</h2><p>All posts sent to LinkedIn</p></div>
    <div id="historyList"><div class="empty"><div class="ei">📜</div>No posts yet.</div></div>
  </div>

</main>

<!-- Modal: Post preview for queue item -->
<div class="modal-bg hidden" id="queueModal">
  <div class="modal">
    <h3>📋 Post Preview</h3>
    <div style="font-size:0.7rem;color:var(--muted);margin-bottom:0.8rem;" id="queueModalMeta"></div>
    <textarea class="inp inp-full textarea" id="queueModalText" style="min-height:220px;"></textarea>
    <div class="modal-actions">
      <button class="btn btn-secondary" onclick="closeModal()">Close</button>
      <button class="btn btn-success" id="queueModalPostBtn">🚀 Post Now</button>
    </div>
  </div>
</div>

<div class="toast" id="toast"></div>

<script>
// ── State ─────────────────────────────────────────────────────────────────────
var allVideos     = [];
var manualSelected = [];
var currentJobId  = null;
var pollTimer     = null;
var currentQueueItemId = null;

// ── Navigation ─────────────────────────────────────────────────────────────────
function showPage(name) {
  document.querySelectorAll('.page').forEach(function(p){ p.classList.remove('active'); });
  document.querySelectorAll('.nav-item').forEach(function(n){ n.classList.remove('active'); });
  document.getElementById('page-'+name).classList.add('active');
  document.getElementById('nav-'+name).classList.add('active');
  if (name === 'videos')  renderVideos();
  if (name === 'manual')  renderManualVideos();
  if (name === 'queue')   loadQueue();
  if (name === 'history') loadHistory();
  if (name === 'dashboard') loadDashboard();
}

// ── Toast ──────────────────────────────────────────────────────────────────────
function toast(msg, type) {
  var t = document.getElementById('toast');
  t.textContent = msg;
  t.className = 'toast ' + (type||'tinfo') + ' show';
  setTimeout(function(){ t.className = 'toast'; }, 3500);
}

// ── Health check ───────────────────────────────────────────────────────────────
async function checkHealth() {
  try {
    var r = await fetch('/api/health');
    var d = await r.json();
    function dot(id, ok) {
      document.getElementById(id).className = 'dot ' + (ok ? 'dok' : 'derr');
    }
    dot('dotAAI', d.whisper);
    dot('dotAnt', d.ollama);
    dot('dotLI',  d.linkedin_email && d.linkedin_pass);
  } catch(e) {}
}

// ── Job polling ────────────────────────────────────────────────────────────────
function pollJob(jobId, onDone, onError, statusEl) {
  if (pollTimer) clearInterval(pollTimer);
  pollTimer = setInterval(async function() {
    try {
      var r = await fetch('/api/jobs/' + jobId);
      var d = await r.json();
      if (statusEl) statusEl.innerHTML = '<span class="spin"></span> ' + (d.status === 'running' ? 'Working...' : d.status);
      if (d.status === 'done') {
        clearInterval(pollTimer);
        if (onDone) onDone(d.result);
      } else if (d.status === 'error') {
        clearInterval(pollTimer);
        if (onError) onError(d.error);
      }
    } catch(e) {}
  }, 1500);
}

// ── Dashboard ──────────────────────────────────────────────────────────────────
async function loadDashboard() {
  var [vr, qr, pr] = await Promise.all([
    fetch('/api/videos').then(r=>r.json()),
    fetch('/api/queue').then(r=>r.json()),
    fetch('/api/posts').then(r=>r.json()),
  ]);
  allVideos = vr;
  document.getElementById('stat-videos').textContent  = vr.length;
  document.getElementById('stat-ready').textContent   = vr.filter(v=>v.status==='ready').length;
  document.getElementById('stat-queued').textContent  = qr.filter(q=>q.status==='scheduled').length;
  document.getElementById('stat-posted').textContent  = pr.length;

  // Next schedule
  var scheduled = qr.filter(q=>q.status==='scheduled');
  var schedHtml = scheduled.length === 0
    ? '<div class="alert alert-info">No posts queued. Use Quick Actions below to prepare.</div>'
    : scheduled.map(function(q){
        return '<div style="display:flex;align-items:center;gap:1rem;padding:0.5rem 0;border-bottom:1px solid var(--border);">'
          + '<span style="font-size:0.8rem;color:var(--a2);font-weight:600;width:80px;">'+q.day_label+'</span>'
          + '<span style="font-size:0.72rem;color:var(--muted);">'+new Date(q.scheduled_for).toLocaleString()+'</span>'
          + '<span style="font-size:0.72rem;color:var(--muted2);flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">'+q.post_text.substring(0,80)+'...</span>'
          + '</div>';
      }).join('');
  document.getElementById('nextSchedule').innerHTML = schedHtml;

  // Top videos
  var ready = vr.filter(v=>v.status==='ready').sort(function(a,b){ return b.scores.total - a.scores.total; }).slice(0,5);
  document.getElementById('topVideosList').innerHTML = ready.length === 0
    ? '<div class="empty"><div class="ei">🎯</div>Process videos to see scores</div>'
    : ready.map(function(v,i){
        return '<div style="display:flex;align-items:center;gap:0.8rem;padding:0.5rem 0;border-bottom:1px solid var(--border);">'
          + '<span style="font-size:1rem;width:24px;text-align:center;">'+(i===0?'🥇':i===1?'🥈':i===2?'🥉':'🏅')+'</span>'
          + '<span style="flex:1;font-size:0.82rem;color:var(--bright);">'+escHtml(v.title||v.url)+'</span>'
          + '<span style="font-size:0.85rem;font-weight:700;color:var(--accent);">'+v.scores.total.toFixed(1)+'</span>'
          + '</div>';
      }).join('');
}

// ── Videos page ───────────────────────────────────────────────────────────────
async function loadVideos() {
  var r = await fetch('/api/videos');
  allVideos = await r.json();
}

function renderVideos() {
  loadVideos().then(function(){
    var el = document.getElementById('videoList');
    if (allVideos.length === 0) {
      el.innerHTML = '<div class="empty"><div class="ei">🎬</div>No videos yet. Add an Instagram URL above.</div>';
      return;
    }
    el.innerHTML = allVideos.map(function(v){
      var sb = v.status === 'ready' ? 'sb-ready' : v.status === 'error' ? 'sb-error' : v.status === 'processing' ? 'sb-processing' : 'sb-pending';
      var scores = v.status === 'ready'
        ? '<div class="vc-scores">'
          + '<div class="score-box"><div class="sv">'+v.scores.creativity+'</div><div class="sl">Creat</div></div>'
          + '<div class="score-box"><div class="sv">'+v.scores.newness+'</div><div class="sl">New</div></div>'
          + '<div class="score-box"><div class="sv">'+v.scores.se_useful+'</div><div class="sl">SE</div></div>'
          + '<div class="score-box score-total"><div class="sv">'+v.scores.total.toFixed(1)+'</div><div class="sl">Total</div></div>'
          + '</div>' : '';
      return '<div class="video-card" id="vc-'+v.id+'">'
        + '<div class="vc-info">'
        +   '<div class="vc-title">'+(v.title || 'Untitled — waiting to process')+'</div>'
        +   '<div class="vc-url">'+escHtml(v.url)+'</div>'
        +   '<div class="vc-status"><span class="status-badge '+sb+'">'+v.status+'</span>'
        +     (v.error ? '<span style="font-size:0.65rem;color:var(--red);">'+escHtml(v.error.substring(0,60))+'</span>' : '')
        +   '</div>'
        + '</div>'
        + scores
        + '<div class="vc-actions">'
        +   (v.status !== 'processing' ? '<button class="btn btn-secondary btn-sm" onclick="processOne(\''+v.id+'\')">⚙ Process</button>' : '<span class="spin"></span>')
        +   '<button class="btn btn-danger btn-sm" onclick="deleteVideo(\''+v.id+'\')">✕</button>'
        + '</div>'
        + '</div>';
    }).join('');
  });
}

async function addVideo() {
  var url = document.getElementById('newUrl').value.trim();
  if (!url) return;
  var r = await fetch('/api/videos', { method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({url}) });
  var d = await r.json();
  if (d.error) { toast(d.error, 'terr'); return; }
  document.getElementById('newUrl').value = '';
  toast('Video added', 'tok');
  renderVideos();
}

async function deleteVideo(id) {
  await fetch('/api/videos/'+id, { method:'DELETE' });
  toast('Removed', 'tinfo');
  renderVideos();
}

async function processOne(id) {
  var r = await fetch('/api/videos/'+id+'/process', { method:'POST' });
  var d = await r.json();
  if (d.error) { toast(d.error, 'terr'); return; }
  toast('Processing started...', 'tinfo');
  var card = document.getElementById('vc-'+id);
  pollJob(d.job_id, function(){ renderVideos(); toast('Video ready!','tok'); }, function(err){ toast('Error: '+err,'terr'); renderVideos(); });
}

async function processAll() {
  var r = await fetch('/api/videos/process-all', { method:'POST' });
  var d = await r.json();
  toast('Processing all videos...', 'tinfo');
  pollJob(d.job_id, function(){ renderVideos(); loadDashboard(); toast('All videos processed!','tok'); }, function(e){ toast('Error: '+e,'terr'); });
}

// ── Manual post page ───────────────────────────────────────────────────────────
function renderManualVideos() {
  manualSelected = [];
  document.getElementById('genPostBtn').disabled = true;
  document.getElementById('manualSelCount').textContent = '0 selected';
  document.getElementById('manualPreviewCard').style.display = 'none';

  loadVideos().then(function(){
    var ready = allVideos.filter(function(v){ return v.status === 'ready' && v.transcript; });
    var el = document.getElementById('manualVideoList');
    if (ready.length === 0) {
      el.innerHTML = '<div class="empty"><div class="ei">🎬</div>No processed videos yet. Go to Videos and process some.</div>';
      return;
    }
    el.innerHTML = ready.map(function(v){
      return '<div class="video-card" id="mvc-'+v.id+'" onclick="toggleManualSel(\''+v.id+'\')" style="cursor:pointer;">'
        + '<div class="vc-sel" id="msel-'+v.id+'"></div>'
        + '<div class="vc-info">'
        +   '<div class="vc-title">'+escHtml(v.title||v.url)+'</div>'
        +   '<div class="vc-url">Score: '+v.scores.total.toFixed(1)+' &nbsp;|&nbsp; '+Math.floor((v.transcript||'').split(' ').length)+' words</div>'
        + '</div>'
        + '<div class="vc-scores">'
        +   '<div class="score-box score-total"><div class="sv">'+v.scores.total.toFixed(1)+'</div><div class="sl">Score</div></div>'
        + '</div>'
        + '</div>';
    }).join('');
  });
}

function toggleManualSel(id) {
  var idx = manualSelected.indexOf(id);
  if (idx > -1) {
    manualSelected.splice(idx, 1);
  } else {
    if (manualSelected.length >= 2) { toast('Max 2 videos','terr'); return; }
    manualSelected.push(id);
  }
  manualSelected.forEach(function(sid){
    document.getElementById('mvc-'+sid).classList.add('selected');
    document.getElementById('msel-'+sid).classList.add('checked');
    document.getElementById('msel-'+sid).textContent = '✓';
  });
  allVideos.filter(function(v){ return manualSelected.indexOf(v.id) === -1; }).forEach(function(v){
    var el = document.getElementById('mvc-'+v.id);
    if (el) el.classList.remove('selected');
    var sel = document.getElementById('msel-'+v.id);
    if (sel) { sel.classList.remove('checked'); sel.textContent = ''; }
  });
  document.getElementById('manualSelCount').textContent = manualSelected.length + ' selected';
  document.getElementById('genPostBtn').disabled = manualSelected.length === 0;
}

async function generateManualPost() {
  if (manualSelected.length === 0) return;
  document.getElementById('genPostBtn').disabled = true;
  document.getElementById('manualPostStatus').innerHTML = '<span class="spin"></span> Generating...';
  document.getElementById('manualPreviewCard').style.display = 'block';
  document.getElementById('manualPostText').value = 'Generating post...';

  var r = await fetch('/api/manual/generate', {
    method: 'POST',
    headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ video_ids: manualSelected })
  });
  var d = await r.json();
  if (d.error) { toast(d.error,'terr'); document.getElementById('genPostBtn').disabled=false; return; }

  pollJob(d.job_id,
    function(text){
      document.getElementById('manualPostText').value = text;
      document.getElementById('manualPostStatus').textContent = '✓ Post generated';
      document.getElementById('genPostBtn').disabled = false;
      toast('Post generated!','tok');
    },
    function(err){
      document.getElementById('manualPostStatus').textContent = 'Error: '+err;
      document.getElementById('genPostBtn').disabled = false;
      toast('Generation failed','terr');
    }
  );
}

function regenerateManual() { generateManualPost(); }

async function postManualNow() {
  var text = document.getElementById('manualPostText').value.trim();
  if (!text) return;
  var el = document.getElementById('manualPostStatus');
  el.innerHTML = '<span class="spin"></span> Posting to LinkedIn...';

  var r = await fetch('/api/manual/post', {
    method: 'POST',
    headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ post_text: text, video_ids: manualSelected })
  });
  var d = await r.json();
  pollJob(d.job_id,
    function(){ el.textContent = '✅ Posted to LinkedIn!'; toast('Posted!','tok'); },
    function(err){ el.textContent = 'Failed: '+err; toast('Post failed','terr'); }
  );
}

function copyManualPost() {
  var text = document.getElementById('manualPostText').value;
  navigator.clipboard.writeText(text).then(function(){ toast('Copied!','tok'); });
}

// ── Queue page ─────────────────────────────────────────────────────────────────
async function loadQueue() {
  var r = await fetch('/api/queue');
  var queue = await r.json();
  var el = document.getElementById('queueList');
  if (queue.length === 0) {
    el.innerHTML = '<div class="empty"><div class="ei">📅</div>No posts queued. Click Prepare Weekend Queue.</div>';
    return;
  }
  el.innerHTML = queue.map(function(q){
    var stCls = q.status==='posted' ? 'status-posted' : q.status==='failed' ? 'status-failed' : 'status-scheduled';
    var dt = new Date(q.scheduled_for).toLocaleString();
    return '<div class="queue-card">'
      + '<div class="qc-header">'
      +   '<span class="qc-day">'+q.day_label+'</span>'
      +   '<span class="qc-time">'+dt+'</span>'
      +   '<span class="'+stCls+'" style="font-size:0.72rem;">●&nbsp;'+q.status+'</span>'
      + '</div>'
      + '<div class="qc-videos">📹 '+escHtml((q.video_titles||[]).join(' + '))+'</div>'
      + '<div class="qc-preview">'+escHtml(q.post_text)+'</div>'
      + '<div class="qc-actions">'
      +   '<button class="btn btn-secondary btn-sm" onclick="openQueueModal(\''+q.id+'\')">👁 Preview / Edit</button>'
      +   (q.status==='scheduled' ? '<button class="btn btn-success btn-sm" onclick="postQueueNow(\''+q.id+'\')">🚀 Post Now</button>' : '')
      +   '<button class="btn btn-danger btn-sm" onclick="deleteQueueItem(\''+q.id+'\')">✕</button>'
      + '</div>'
      + '</div>';
  }).join('');
}

async function prepareQueue() {
  toast('Preparing weekend queue... this may take a few minutes','tinfo');
  var statusEl = document.getElementById('queueJobStatus');
  statusEl.innerHTML = '<div class="alert alert-info"><span class="spin"></span> Scoring videos and generating posts...</div>';
  var r = await fetch('/api/queue/prepare', {method:'POST'});
  var d = await r.json();
  pollJob(d.job_id,
    function(){ statusEl.innerHTML = '<div class="alert" style="background:rgba(52,211,153,0.08);border-color:rgba(52,211,153,0.2);color:var(--a3);">✅ Weekend queue ready!</div>'; loadQueue(); loadDashboard(); toast('Queue prepared!','tok'); },
    function(err){ statusEl.innerHTML = '<div class="alert alert-err">Error: '+err+'</div>'; toast('Failed','terr'); }
  );
}

function openQueueModal(itemId) {
  currentQueueItemId = itemId;
  fetch('/api/queue').then(r=>r.json()).then(function(queue){
    var item = queue.find(function(q){ return q.id === itemId; });
    if (!item) return;
    document.getElementById('queueModalMeta').textContent = item.day_label + ' · ' + new Date(item.scheduled_for).toLocaleString();
    document.getElementById('queueModalText').value = item.post_text;
    document.getElementById('queueModal').classList.remove('hidden');
    document.getElementById('queueModalPostBtn').onclick = function(){ postQueueNow(itemId); closeModal(); };
  });
}

function closeModal() {
  document.getElementById('queueModal').classList.add('hidden');
}

async function postQueueNow(itemId) {
  toast('Posting to LinkedIn...','tinfo');
  var r = await fetch('/api/queue/'+itemId+'/post-now', {method:'POST'});
  var d = await r.json();
  pollJob(d.job_id,
    function(){ toast('Posted!','tok'); loadQueue(); },
    function(err){ toast('Failed: '+err,'terr'); loadQueue(); }
  );
}

async function deleteQueueItem(itemId) {
  await fetch('/api/queue/'+itemId, {method:'DELETE'});
  toast('Removed','tinfo');
  loadQueue();
}

// ── History page ───────────────────────────────────────────────────────────────
async function loadHistory() {
  var r = await fetch('/api/posts');
  var posts = await r.json();
  var el = document.getElementById('historyList');
  if (posts.length === 0) {
    el.innerHTML = '<div class="empty"><div class="ei">📜</div>No posts yet.</div>';
    return;
  }
  el.innerHTML = posts.map(function(p){
    var dt = p.posted_at ? new Date(p.posted_at).toLocaleString() : '';
    return '<div class="post-card">'
      + '<div class="pc-header">'
      +   '<span class="pc-date">'+dt+'</span>'
      +   '<span class="pc-type">'+p.type+'</span>'
      + '</div>'
      + (p.video_titles ? '<div style="font-size:0.7rem;color:var(--muted);margin-bottom:0.5rem;">📹 '+escHtml((p.video_titles||[]).join(' + '))+'</div>' : '')
      + '<div class="pc-text">'+escHtml(p.post_text)+'</div>'
      + '<div style="margin-top:0.6rem;"><button class="btn btn-secondary btn-xs" onclick="copyPost(\''+escAttr(p.post_text)+'\')">📋 Copy</button></div>'
      + '</div>';
  }).join('');
}

function copyPost(text) {
  navigator.clipboard.writeText(text).then(function(){ toast('Copied!','tok'); });
}

// ── Utils ─────────────────────────────────────────────────────────────────────
function escHtml(s) {
  return String(s||'').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
}
function escAttr(s) {
  return String(s||'').replace(/'/g,'&#39;').replace(/\n/g,'\\n');
}

// ── Init ───────────────────────────────────────────────────────────────────────
checkHealth();
loadDashboard();
setInterval(checkHealth, 30000);
</script>
</body>
</html>"""


if __name__ == "__main__":
    aai = bool(os.getenv("ASSEMBLYAI_API_KEY","").strip())
    ant = bool(os.getenv("ANTHROPIC_API_KEY","").strip())
    lie = bool(os.getenv("LINKEDIN_EMAIL","").strip())
    print("\n" + "="*60)
    print("  InstaScheduler — Instagram → LinkedIn Automation")
    print("  Open: http://localhost:5001")
    print("="*60)
    print(f"  AssemblyAI : {'✓' if aai else '✗ set ASSEMBLYAI_API_KEY in .env'}")
    print(f"  Anthropic  : {'✓' if ant else '✗ set ANTHROPIC_API_KEY in .env'}")
    print(f"  LinkedIn   : {'✓' if lie else '✗ set LINKEDIN_EMAIL + LINKEDIN_PASSWORD in .env'}")
    print("="*60+"\n")
    app.run(host="0.0.0.0", port=5001, debug=False)
