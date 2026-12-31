#!/usr/bin/env python3
"""
Cutout Video App — Deepak ke liye local web app.
cutout_engine.py (2D paper-cutout engine) ko app se jodta hai:
title + Hindi script + photos + voiceover -> automatic MP4 render.
Chalana: ./run.sh  phir browser me http://localhost:8765
"""
import os, sys, json, math, time, uuid, threading, subprocess, traceback, gc

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
UPLOADS = os.path.join(BASE, "uploads")
OUTPUTS = os.path.join(BASE, "outputs")
os.makedirs(UPLOADS, exist_ok=True)
os.makedirs(OUTPUTS, exist_ok=True)

from flask import Flask, request, jsonify, send_file, send_from_directory
import cairo
from PIL import Image
from cutout_engine import (
    Camera2D, VideoWriter30FPS, draw_top_title_banner, draw_torn_paper_subtitle,
    composite_torn_paper_transition, pil_to_cairo_surface, apply_paper_grain,
    generate_warm_nostalgia_bgm, mix_voiceover_and_nostalgia_audio, get_canvas_size,
)

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 100 * 1024 * 1024

@app.after_request
def add_cors(resp):
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
    return resp

@app.route("/api/health")
def api_health():
    return jsonify(ok=True, app="cutout-video")
JOBS = {}  # job_id -> {status, progress, message, video}

def audio_duration(path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "csv=p=0", path], capture_output=True, text=True)
    return float(out.stdout.strip() or 0)

def cover_fit(path, w, h):
    """Photo kholo, pehle halki karo (badi photo RAM khaati hai), phir cover-fit."""
    with Image.open(path) as img:
        img.draft("RGB", (1600, 1600))  # JPEG ko decode par hi chhota karo
        img = img.convert("RGB")
        if max(img.size) > 1600:
            img.thumbnail((1600, 1600), Image.LANCZOS)
        scale = max(w / img.width, h / img.height)
        nw, nh = int(img.width * scale + 0.5), int(img.height * scale + 0.5)
        img = img.resize((nw, nh), Image.LANCZOS)
        x, y = (nw - w) // 2, (nh - h) // 2
        return img.crop((x, y, x + w, y + h))

def subtitle_chunks(script, total_dur):
    """Script ko 4-7 shabd ke tukdon me baanto, samay shabd-ginti ke hisaab se."""
    words = script.replace("\n", " ").split()
    if not words:
        return []
    chunks, cur = [], []
    for wd in words:
        cur.append(wd)
        if len(cur) >= 6 or wd.endswith(("।", ".", "!", "?")):
            chunks.append(cur); cur = []
    if cur:
        chunks.append(cur)
    total_words = sum(len(c) for c in chunks)
    out, t = [], 0.0
    for c in chunks:
        d = total_dur * len(c) / total_words
        out.append((t, t + d, " ".join(c)))
        t += d
    return out

def render_job(job_id, title, script, photo_paths, voice_mode, audio_path, aspect):
    job = JOBS[job_id]
    try:
        w, h = get_canvas_size(aspect)
        fps = 24  # 720p 24fps: free tier (512MB) par surakshit
        work = os.path.join(OUTPUTS, job_id)
        os.makedirs(work, exist_ok=True)

        # --- Voiceover ---
        job.update(status="voice", progress=5, message="Voiceover ban raha hai...")
        vo_path = os.path.join(work, "voice.mp3")
        if voice_mode == "upload" and audio_path:
            vo_path = audio_path
        elif voice_mode == "tts" and script.strip():
            if os.path.exists("/opt/hatch/bin/tts"):
                subprocess.run(["/opt/hatch/bin/tts", "speak", "--language", "hi",
                                "--text", script, "--output", vo_path],
                               check=True, capture_output=True, text=True, timeout=600)
            else:
                # Online hosting (Render/HF) par edge-tts se Hindi awaaz
                subprocess.run([sys.executable, "-m", "edge_tts",
                                "--voice", "hi-IN-SwaraNeural",
                                "--text", script, "--write-media", vo_path],
                               check=True, capture_output=True, text=True, timeout=600)
        else:
            # bina voice: sirf BGM ke liye khamoshi wala track
            dur0 = max(9.0, 4.0 * len(photo_paths))
            subprocess.run(["ffmpeg", "-y", "-f", "lavfi", "-i",
                            "anullsrc=r=44100:cl=mono", "-t", str(dur0), vo_path],
                           check=True, capture_output=True)
        total_dur = audio_duration(vo_path)
        if total_dur <= 0:
            raise RuntimeError("Audio duration nahi mili")

        # --- BGM mix ---
        job.update(status="audio", progress=15, message="Music mix ho raha hai...")
        n = len(photo_paths)
        scene_dur = total_dur / n
        transitions = [scene_dur * i for i in range(1, n)]
        mix_path = os.path.join(work, "mix.wav")
        mix_voiceover_and_nostalgia_audio(vo_path, mix_path, transition_times=transitions)

        # --- Photos taiyaar: har photo ek baar cairo surface banti hai ---
        job.update(status="render", progress=20, message="Video render ho raha hai...")
        photo_surfs = []
        for p in photo_paths:
            photo_surfs.append(pil_to_cairo_surface(cover_fit(p, w, h)))
        gc.collect()
        subs = subtitle_chunks(script, total_dur)
        out_mp4 = os.path.join(work, "video.mp4")
        writer = VideoWriter30FPS(out_mp4, w, h, mix_path, fps=fps)
        total_frames = int(total_dur * fps)

        # Teen surface baar-baar reuse hote hain, har frame naye nahi bante
        surf_a = cairo.ImageSurface(cairo.FORMAT_ARGB32, w, h)
        surf_b = cairo.ImageSurface(cairo.FORMAT_ARGB32, w, h)
        surf_out = cairo.ImageSurface(cairo.FORMAT_ARGB32, w, h)

        def scene_surface(surf, idx, t_in_scene, t_abs):
            ctx = cairo.Context(surf)
            ctx.set_source_rgb(0.08, 0.07, 0.10); ctx.paint()
            prog = t_in_scene / scene_dur if scene_dur else 0
            zoom_in = (idx % 2 == 0)
            cam = Camera2D.ken_burns(w, h, prog,
                                     z0=1.02 if zoom_in else 1.14,
                                     z1=1.14 if zoom_in else 1.02,
                                     px0=-12 if zoom_in else 12, px1=12 if zoom_in else -12)
            ctx.save(); cam.apply(ctx)
            ctx.set_source_surface(photo_surfs[idx], 0, 0)
            ctx.paint()
            ctx.restore()
            # halka andhera kinara (vignette jaisa)
            ctx.set_source_rgba(0, 0, 0, 0.12); ctx.rectangle(0, h * 0.78, w, h * 0.22); ctx.fill()
            if idx == 0 and title:
                draw_top_title_banner(ctx, w, h, title, sub_tag="CUTOUT VIDEO",
                                      part_badge="PART 1", t=t_in_scene)
            for s0, s1, txt in subs:
                if s0 <= t_abs < s1:
                    draw_torn_paper_subtitle(ctx, w, h, txt)
                    break
            apply_paper_grain(ctx, w, h)
            surf.flush()
            return surf

        for f in range(total_frames):
            t_abs = f / fps
            idx = min(n - 1, int(t_abs // scene_dur))
            t_in = t_abs - idx * scene_dur
            scene_surface(surf_a, idx, t_in, t_abs)
            # agle scene me torn-paper transition
            if idx < n - 1 and t_in > scene_dur - 0.5:
                p = (t_in - (scene_dur - 0.5)) / 0.5
                scene_surface(surf_b, idx + 1, 0.0, t_abs)
                composite_torn_paper_transition(surf_a, surf_b, p, out=surf_out)
                surf_out.flush()
                writer.write_surface(surf_out)
            else:
                writer.write_surface(surf_a)
            if f % 24 == 0:
                job["progress"] = 20 + int(78 * f / total_frames)
                job["message"] = f"Video render ho raha hai... {job['progress']}%"
        writer.close()
        del photo_surfs, surf_a, surf_b, surf_out
        gc.collect()
        job.update(status="done", progress=100, message="Video taiyaar hai!",
                   video=f"/outputs/{job_id}/video.mp4",
                   duration=round(total_dur, 1))
    except Exception as e:
        traceback.print_exc()
        job.update(status="error", progress=0, message=f"Galti ho gayi: {e}")

@app.route("/")
def index():
    return send_from_directory(BASE, "index.html")

@app.route("/manifest.json")
def manifest():
    return send_from_directory(BASE, "manifest.json", mimetype="application/manifest+json")

@app.route("/sw.js")
def service_worker():
    return send_from_directory(BASE, "sw.js", mimetype="application/javascript")

@app.route("/icons/<name>")
def icons(name):
    return send_from_directory(os.path.join(BASE, "icons"), name)

@app.route("/api/info")
def api_info():
    import socket
    ip = "127.0.0.1"
    try:
        sk = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sk.connect(("8.8.8.8", 80)); ip = sk.getsockname()[0]; sk.close()
    except Exception:
        pass
    return jsonify(lan_ip=ip, port=int(os.environ.get("PORT", "8765")))

@app.route("/api/render", methods=["POST"])
def api_render():
    title = request.form.get("title", "").strip()
    script = request.form.get("script", "").strip()
    voice_mode = request.form.get("voice_mode", "tts")
    aspect = request.form.get("aspect", "16:9")
    photos = [f for f in request.files.getlist("photos") if f.filename]
    if not photos:
        return jsonify(error="Kam se kam ek photo upload karo"), 400
    if len(photos) > 12:
        return jsonify(error="Zyada se zyada 12 photo rakho"), 400
    if voice_mode == "tts" and not script:
        return jsonify(error="Voiceover ke liye script likho, ya voice option badlo"), 400
    job_id = uuid.uuid4().hex[:10]
    pdir = os.path.join(UPLOADS, job_id); os.makedirs(pdir, exist_ok=True)
    photo_paths = []
    for i, f in enumerate(photos):
        ext = os.path.splitext(f.filename)[1].lower() or ".jpg"
        p = os.path.join(pdir, f"photo-{i+1:02d}{ext}")
        f.save(p); photo_paths.append(p)
    audio_path = None
    af = request.files.get("audio")
    if af and af.filename:
        audio_path = os.path.join(pdir, "voice-upload" + (os.path.splitext(af.filename)[1].lower() or ".webm"))
        af.save(audio_path)
    JOBS[job_id] = {"status": "queued", "progress": 0, "message": "Shuru ho raha hai..."}
    threading.Thread(target=render_job, daemon=True,
                     args=(job_id, title, script, photo_paths, voice_mode, audio_path, aspect)).start()
    return jsonify(job_id=job_id)

@app.route("/api/status/<job_id>")
def api_status(job_id):
    job = JOBS.get(job_id)
    if not job:
        return jsonify(error="Job nahi mila"), 404
    return jsonify(job)

@app.route("/outputs/<job_id>/video.mp4")
def serve_video(job_id):
    path = os.path.join(OUTPUTS, job_id, "video.mp4")
    if not os.path.exists(path):
        return jsonify(error="Video nahi mili"), 404
    return send_file(path, mimetype="video/mp4", conditional=True,
                     as_attachment=("download" in request.args),
                     download_name="cutout-video.mp4")

if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8765"))
    import socket
    ip = "127.0.0.1"
    try:
        sk = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sk.connect(("8.8.8.8", 80)); ip = sk.getsockname()[0]; sk.close()
    except Exception:
        pass
    print(f"Computer par:  http://localhost:{port}")
    print(f"Mobile par (same WiFi):  http://{ip}:{port}")
    app.run(host="0.0.0.0", port=port, threaded=True)
