"""
app.py — 影片中文化工具 Flask Web UI
執行：python app.py
開啟：http://localhost:5000
"""

import json
import os
import queue
import re
import subprocess
import sys
import textwrap
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

# 自動載入 .env
_env_file = Path(__file__).parent / ".env"
if _env_file.exists():
    from dotenv import load_dotenv
    load_dotenv(_env_file)

# Windows：確保 ffmpeg 在 PATH（Linux/Docker 環境已內建，跳過）
if os.name == "nt":
    _ffmpeg_candidates = [
        r"C:\Users\gary.su\AppData\Local\Microsoft\WinGet\Packages\Gyan.FFmpeg_Microsoft.Winget.Source_8wekyb3d8bbwe\ffmpeg-8.1.1-full_build\bin",
        r"C:\Program Files\ffmpeg\bin",
        r"C:\ffmpeg\bin",
    ]
    for _p in _ffmpeg_candidates:
        if os.path.isdir(_p) and _p not in os.environ.get("PATH", ""):
            os.environ["PATH"] = _p + os.pathsep + os.environ.get("PATH", "")
            break

from flask import Flask, Response, render_template, request, jsonify, send_from_directory

app = Flask(__name__)
OUTPUT_BASE = Path(os.environ.get("OUTPUT_DIR", Path(__file__).parent / "output"))

# 啟動時確認 API keys 狀態
print(f"[STARTUP] ANTHROPIC_API_KEY={'SET' if os.environ.get('ANTHROPIC_API_KEY') else 'MISSING'}", flush=True)
print(f"[STARTUP] GROQ_API_KEY={'SET' if os.environ.get('GROQ_API_KEY') else 'MISSING'}", flush=True)
OUTPUT_BASE.mkdir(exist_ok=True)

# job_id → {"status", "done", "error", "url", ...}
jobs: dict[str, dict] = {}
job_queues: dict[str, queue.Queue] = {}

# ─── 啟動時載入既有歷史 ────────────────────────────────────────────────────────
def load_existing_jobs():
    for job_dir in OUTPUT_BASE.iterdir():
        if not job_dir.is_dir():
            continue
        meta_path = job_dir / "meta.json"
        if meta_path.exists():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                jobs[job_dir.name] = {**meta, "done": True, "error": None}
            except Exception:
                pass

load_existing_jobs()

# ─── Routes ───────────────────────────────────────────────────────────────────

@app.route("/")
def index():
    history = _get_history()
    return render_template("index.html", history=history)


@app.route("/health")
def health():
    return jsonify({
        "anthropic": bool(os.environ.get("ANTHROPIC_API_KEY")),
        "groq": bool(os.environ.get("GROQ_API_KEY")),
        "output_dir": str(OUTPUT_BASE),
        "all_keys": [k for k in os.environ.keys()],
    })


@app.route("/submit", methods=["POST"])
def submit():
    url = request.form.get("url", "").strip()
    model = request.form.get("model", "small")
    no_summary = request.form.get("no_summary") == "1"
    if not url:
        return jsonify({"error": "請輸入影片 URL"}), 400

    job_id = str(uuid.uuid4())[:8]
    jobs[job_id] = {"status": "running", "done": False, "error": None, "url": url}
    job_queues[job_id] = queue.Queue()

    threading.Thread(target=run_job, args=(job_id, url, model, no_summary), daemon=True).start()
    return jsonify({"job_id": job_id})


@app.route("/progress/<job_id>")
def progress(job_id: str):
    if job_id not in job_queues:
        return Response("data: {\"type\":\"error\",\"text\":\"job not found\"}\n\n",
                        mimetype="text/event-stream")
    def generate():
        q = job_queues[job_id]
        while True:
            try:
                msg = q.get(timeout=30)
                yield f"data: {json.dumps(msg, ensure_ascii=False)}\n\n"
                if msg.get("type") in ("done", "error"):
                    break
            except queue.Empty:
                yield 'data: {"type":"ping"}\n\n'
    return Response(generate(), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.route("/result/<job_id>")
def result(job_id: str):
    job = jobs.get(job_id)
    if not job or not job.get("done"):
        return "處理中或找不到任務", 404

    out_dir = OUTPUT_BASE / job_id
    summary_path = out_dir / "source_video_summary.md"
    zh_srt_path  = out_dir / "source_video_zh.srt"
    en_srt_path  = out_dir / "source_video_en.srt"

    summary  = summary_path.read_text(encoding="utf-8") if summary_path.exists() else ""
    zh_srt   = zh_srt_path.read_text(encoding="utf-8")  if zh_srt_path.exists()  else ""

    # 本地影片檔案（若已下載）
    video_file = None
    for ext in ["mp4", "mkv", "webm", "mov"]:
        p = out_dir / f"source_video.{ext}"
        if p.exists():
            video_file = p.name
            break

    # YouTube embed
    url = job.get("url", "")
    yt_id = _extract_youtube_id(url)

    segments = parse_srt_segments(zh_srt)
    zh_vtt   = srt_to_vtt(zh_srt) if zh_srt else ""

    return render_template(
        "result.html",
        job_id=job_id,
        url=url,
        title=job.get("title", url),
        platform=job.get("platform", ""),
        summary_html=markdown_to_html(summary),
        segments=segments,
        zh_vtt=zh_vtt,
        video_file=video_file,
        yt_id=yt_id,
        has_mkv=(out_dir / "source_video_subtitled.mkv").exists(),
    )


@app.route("/history")
def history():
    return render_template("history.html", history=_get_history())


@app.route("/delete/<job_id>", methods=["POST"])
def delete_job(job_id: str):
    import shutil
    out_dir = OUTPUT_BASE / job_id
    if out_dir.exists():
        shutil.rmtree(out_dir)
    jobs.pop(job_id, None)
    job_queues.pop(job_id, None)
    return jsonify({"ok": True})


@app.route("/download_video/<job_id>", methods=["POST"])
def download_video_for_job(job_id: str):
    """按需下載完整影片並封裝 MKV"""
    job = jobs.get(job_id)
    if not job:
        return jsonify({"error": "找不到任務"}), 404

    out_dir = OUTPUT_BASE / job_id
    mkv_path = out_dir / "source_video_subtitled.mkv"
    if mkv_path.exists():
        return jsonify({"ok": True, "file": mkv_path.name})

    def do_download():
        try:
            video_path = _download_video(job["url"], out_dir, lambda t: None)
            zh_srt = out_dir / "source_video_zh.srt"
            en_srt = out_dir / "source_video_en.srt"
            _mux(video_path, out_dir, lambda t: None)
            # 更新 meta
            meta_path = out_dir / "meta.json"
            if meta_path.exists():
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                meta["has_video"] = True
                meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
                jobs[job_id]["has_video"] = True
        except Exception as e:
            print(f"[download_video] 失敗: {e}")

    threading.Thread(target=do_download, daemon=True).start()
    return jsonify({"ok": True, "message": "背景下載中，請稍後重新整理頁面"})


@app.route("/output/<job_id>/<filename>")
def serve_output(job_id: str, filename: str):
    return send_from_directory(OUTPUT_BASE / job_id, filename)


@app.route("/generate_report/<job_id>", methods=["POST"])
def generate_report_for_job(job_id: str):
    """對舊紀錄補生成報告 + PPTX"""
    job = jobs.get(job_id)
    out_dir = OUTPUT_BASE / job_id
    zh_json = out_dir / "source_video_zh.json"

    if not zh_json.exists():
        return jsonify({"error": "找不到字幕快取，無法生成報告"}), 404

    with open(zh_json, encoding="utf-8") as f:
        zh_segments = json.load(f)

    title = (job or {}).get("title", "影片")
    url   = (job or {}).get("url", "")

    def do_work():
        try:
            report_data = _generate_report(zh_segments, out_dir, title, url, print)
            _generate_pptx(report_data, out_dir, title, print)
        except Exception as e:
            print(f"[generate_report] 失敗: {e}")

    threading.Thread(target=do_work, daemon=True).start()
    return jsonify({"ok": True, "message": "背景生成中，約 30 秒後重新整理頁面"})


# ─── Job runner ───────────────────────────────────────────────────────────────

def run_job(job_id: str, url: str, model: str, no_summary: bool):
    q = job_queues[job_id]
    out_dir = OUTPUT_BASE / job_id
    out_dir.mkdir(parents=True, exist_ok=True)

    def send(text: str, type_: str = "log"):
        q.put({"type": type_, "text": text})

    def send_progress(pct: int, eta: str = ""):
        q.put({"type": "progress", "pct": pct, "eta": eta})

    try:
        if not os.environ.get("ANTHROPIC_API_KEY"):
            raise RuntimeError("未設定 ANTHROPIC_API_KEY 環境變數")

        # ① 取得影片資訊
        send("▶ 取得影片資訊...")
        info = _get_video_info(url)
        title    = info.get("title", url)
        platform = info.get("platform", _detect_platform(url))
        duration = info.get("duration", 0)
        send(f"  📹 {title}")
        jobs[job_id].update({"title": title, "platform": platform})

        # ② 下載音訊
        send("▶ 下載音訊（僅音訊，省空間）...")
        audio_path = _download_audio(url, out_dir, send)
        send(f"✓ 音訊下載完成：{audio_path.name}（{audio_path.stat().st_size//1024} KB）")

        # ③ Whisper 轉錄
        send(f"▶ 語音轉文字（Whisper {model}）...")
        send_progress(0)
        segments = _transcribe(audio_path, model, send, send_progress)
        send(f"✓ 轉錄完成，共 {len(segments)} 段")
        send_progress(100)

        # 刪除音訊（節省空間）
        audio_path.unlink(missing_ok=True)

        # ④ 翻譯
        send("▶ 翻譯成繁體中文（Haiku）...")
        zh_segments = _translate(segments, out_dir, send)
        send("✓ 翻譯完成")

        # ⑤ 摘要 + 完整報告 + PPTX
        if not no_summary:
            send("▶ 分析影片重點（Sonnet）...")
            _analyze(zh_segments, out_dir, send)
            send("✓ 摘要完成")

            send("▶ 生成完整結構化報告...")
            report_data = _generate_report(zh_segments, out_dir, title, url, send)
            send("✓ 報告完成（_report.md）")

            send("▶ 生成簡報 PPTX...")
            _generate_pptx(report_data, out_dir, title, send)
            send("✓ 簡報完成（_slides.pptx）")

        # ⑥ 寫入 meta
        meta = {
            "title": title,
            "url": url,
            "platform": platform,
            "duration": duration,
            "created_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "model": model,
            "has_summary": not no_summary,
            "has_video": False,
            "status": "done",
        }
        (out_dir / "meta.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        jobs[job_id].update({**meta, "done": True, "status": "done"})

        q.put({"type": "done", "job_id": job_id})

    except Exception as e:
        jobs[job_id].update({"error": str(e), "status": "error"})
        q.put({"type": "error", "text": str(e)})


# ─── Processing ───────────────────────────────────────────────────────────────

def _get_video_info(url: str) -> dict:
    try:
        cmd = [sys.executable, "-m", "yt_dlp", "--dump-json", "--no-playlist", url]
        cookies_file = Path(__file__).parent / "cookies.txt"
        if cookies_file.exists():
            cmd += ["--cookies", str(cookies_file)]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if result.returncode == 0:
            data = json.loads(result.stdout)
            return {
                "title": data.get("title", ""),
                "platform": data.get("extractor_key", "").lower(),
                "duration": data.get("duration", 0),
            }
    except Exception:
        pass
    return {"title": "", "platform": _detect_platform(url), "duration": 0}


def _detect_platform(url: str) -> str:
    url = url.lower()
    if "youtube.com" in url or "youtu.be" in url:
        return "youtube"
    if "twitter.com" in url or "x.com" in url:
        return "twitter"
    if "facebook.com" in url or "fb.watch" in url:
        return "facebook"
    if "instagram.com" in url:
        return "instagram"
    if "tiktok.com" in url:
        return "tiktok"
    if "bilibili.com" in url:
        return "bilibili"
    return "other"


def _download_audio(url: str, out_dir: Path, send) -> Path:
    """只下載音訊（m4a/mp3），大幅節省空間"""
    cookies_file = Path(__file__).parent / "cookies.txt"
    cmd = [
        sys.executable, "-m", "yt_dlp",
        "--no-playlist",
        "-f", "bestaudio[ext=m4a]/bestaudio/best",
        "-x",  # 只保留音訊
        "--audio-format", "mp3",
        "-o", str(out_dir / "source_audio.%(ext)s"),
    ]
    if cookies_file.exists():
        cmd += ["--cookies", str(cookies_file)]
    cmd.append(url)

    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    for line in proc.stdout:
        line = line.rstrip()
        if line and ("[download]" in line or "[ExtractAudio]" in line):
            send(f"  {line}")
    proc.wait()
    if proc.returncode != 0:
        raise RuntimeError("音訊下載失敗，請確認 URL 或 cookies.txt")

    matches = list(out_dir.glob("source_audio.*"))
    if matches:
        return sorted(matches, key=lambda p: p.stat().st_size, reverse=True)[0]
    raise RuntimeError("下載後找不到音訊檔案")


def _download_video(url: str, out_dir: Path, send) -> Path:
    """按需下載完整影片"""
    cookies_file = Path(__file__).parent / "cookies.txt"
    cmd = [
        sys.executable, "-m", "yt_dlp",
        "--no-playlist",
        "-f", "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
        "-o", str(out_dir / "source_video.%(ext)s"),
    ]
    if cookies_file.exists():
        cmd += ["--cookies", str(cookies_file)]
    cmd.append(url)

    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    for line in proc.stdout:
        line = line.rstrip()
        if line:
            send(f"  {line}")
    proc.wait()
    if proc.returncode != 0:
        raise RuntimeError("影片下載失敗")

    matches = [p for p in out_dir.glob("source_video.*")
               if p.suffix.lower() not in (".json", ".srt", ".vtt", ".md", ".txt")]
    if matches:
        return sorted(matches, key=lambda p: p.stat().st_size, reverse=True)[0]
    raise RuntimeError("下載後找不到影片檔案")


def _transcribe(audio_path: Path, model_name: str, send, send_progress) -> list[dict]:
    """使用 Groq Whisper API 轉錄（雲端，秒速，0 CPU）"""
    from groq import Groq

    json_path = audio_path.parent / "source_video_segments.json"
    if json_path.exists():
        send("  (快取存在，跳過轉錄)")
        with open(json_path, encoding="utf-8") as f:
            return json.load(f)

    groq_key = os.environ.get("GROQ_API_KEY", "")
    if not groq_key:
        raise RuntimeError("未設定 GROQ_API_KEY，請至 console.groq.com 申請並加入 .env")

    client = Groq(api_key=groq_key)

    # Groq 限制單檔 25MB，超過則切段
    MAX_BYTES = 24 * 1024 * 1024
    file_size = audio_path.stat().st_size
    send(f"  音訊大小：{file_size // 1024} KB")

    send_progress(10, "上傳中...")

    if file_size <= MAX_BYTES:
        # 直接送出
        send("  上傳至 Groq 轉錄...")
        with open(audio_path, "rb") as f:
            resp = client.audio.transcriptions.create(
                model="whisper-large-v3",
                file=f,
                response_format="verbose_json",
                timestamp_granularities=["segment"],
            )
        send_progress(90, "處理中...")
        segments = _groq_segments_to_whisper(resp.segments or [])
    else:
        # 切段處理（每段 < 25MB）
        send(f"  音訊超過 25MB，分段上傳...")
        segments = _transcribe_chunked(client, audio_path, send, send_progress)

    send_progress(99, "儲存中...")
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(segments, f, ensure_ascii=False, indent=2)
    _write_srt(segments, audio_path.parent / "source_video_en.srt")
    return segments


def _groq_segments_to_whisper(groq_segs) -> list[dict]:
    """將 Groq 回傳格式轉成與 Whisper 相容的格式（相容 dict 和 object）"""
    result = []
    for seg in groq_segs:
        if isinstance(seg, dict):
            result.append({
                "start": float(seg.get("start", 0)),
                "end": float(seg.get("end", 0)),
                "text": seg.get("text", "").strip(),
            })
        else:
            result.append({
                "start": float(seg.start),
                "end": float(seg.end),
                "text": seg.text.strip(),
            })
    return result


def _transcribe_chunked(client, audio_path: Path, send, send_progress) -> list[dict]:
    """用 ffmpeg 切成多段再分別轉錄，處理超過 25MB 的音訊"""
    import math

    # 取得音訊時長
    probe = subprocess.run(
        ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format", str(audio_path)],
        capture_output=True, text=True
    )
    duration = float(json.loads(probe.stdout)["format"]["duration"])

    # 每段切 600 秒（10 分鐘）
    chunk_sec = 600
    n_chunks = math.ceil(duration / chunk_sec)
    all_segments = []
    chunk_dir = audio_path.parent / "_chunks"
    chunk_dir.mkdir(exist_ok=True)

    for i in range(n_chunks):
        start = i * chunk_sec
        chunk_path = chunk_dir / f"chunk_{i:03d}.mp3"
        subprocess.run([
            "ffmpeg", "-y", "-i", str(audio_path),
            "-ss", str(start), "-t", str(chunk_sec),
            "-q:a", "5", str(chunk_path)
        ], capture_output=True)

        pct = int(10 + (i / n_chunks) * 80)
        send(f"  轉錄第 {i+1}/{n_chunks} 段...")
        send_progress(pct, f"第 {i+1}/{n_chunks} 段")

        with open(chunk_path, "rb") as f:
            resp = client.audio.transcriptions.create(
                model="whisper-large-v3",
                file=f,
                response_format="verbose_json",
                timestamp_granularities=["segment"],
            )

        for seg in (resp.segments or []):
            all_segments.append({
                "start": float(seg.start) + start,
                "end": float(seg.end) + start,
                "text": seg.text.strip(),
            })
        chunk_path.unlink(missing_ok=True)

    # 清理暫存目錄
    import shutil
    shutil.rmtree(chunk_dir, ignore_errors=True)
    return all_segments


def _translate(segments: list[dict], out_dir: Path, send) -> list[dict]:
    import anthropic

    zh_json = out_dir / "source_video_zh.json"
    if zh_json.exists():
        send("  (快取存在，跳過翻譯)")
        with open(zh_json, encoding="utf-8") as f:
            return json.load(f)

    client = anthropic.Anthropic()
    BATCH = 80
    zh_segments = []
    total = (len(segments) + BATCH - 1) // BATCH

    for i in range(total):
        batch = segments[i * BATCH:(i + 1) * BATCH]
        send(f"  翻譯第 {i+1}/{total} 批...")
        numbered = "\n".join(f"[{j+1}] {s['text'].strip()}" for j, s in enumerate(batch))
        msg = client.messages.create(
            model="claude-haiku-4-5",
            max_tokens=4096,
            messages=[{"role": "user", "content":
                "請將以下字幕翻譯成繁體中文。保留 [數字] 編號，只輸出翻譯，不加說明。\n\n" + numbered
            }],
        )
        translated = _parse_numbered(msg.content[0].text, len(batch))
        for seg, zh in zip(batch, translated):
            zh_segments.append({**seg, "text": zh})

    with open(zh_json, "w", encoding="utf-8") as f:
        json.dump(zh_segments, f, ensure_ascii=False, indent=2)
    _write_srt(zh_segments, out_dir / "source_video_zh.srt")
    return zh_segments


def _analyze(segments: list[dict], out_dir: Path, send):
    import anthropic

    summary_path = out_dir / "source_video_summary.md"
    if summary_path.exists():
        send("  (快取存在，跳過摘要)")
        return

    client = anthropic.Anthropic()
    full_text = " ".join(s["text"].strip() for s in segments)
    if len(full_text) > 6000:
        full_text = full_text[:6000] + "\n...[以下省略]"

    msg = client.messages.create(
        model="claude-sonnet-4-5",
        max_tokens=2048,
        messages=[{"role": "user", "content": textwrap.dedent(f"""
            以下是影片逐字稿，請用繁體中文整理結構化摘要。

            ## 背景
            （影片主題、說話者、討論場景）

            ## 主要論點
            （條列式，3~7 點核心觀點）

            ## 結論
            （核心主張或行動建議）

            ## 關鍵詞
            （5~10 個重要詞彙）

            ---
            {full_text}
        """).strip()}],
    )
    summary_path.write_text(msg.content[0].text, encoding="utf-8")


def _generate_report(segments: list[dict], out_dir: Path, title: str, url: str, send) -> dict:
    """生成豐富結構化報告 Markdown，含時間軸、完整論點、引用句"""
    import anthropic

    report_path = out_dir / "source_video_report.md"
    if report_path.exists():
        send("  (快取存在，跳過報告)")
        # 嘗試回傳解析後的結構
        return {"raw": report_path.read_text(encoding="utf-8")}

    client = anthropic.Anthropic()

    # 建立時間軸文字稿（每段帶時間）
    timeline_text = ""
    for seg in segments:
        h = int(seg["start"] // 3600)
        m = int((seg["start"] % 3600) // 60)
        s = int(seg["start"] % 60)
        timeline_text += f"[{h:02d}:{m:02d}:{s:02d}] {seg['text'].strip()}\n"
    if len(timeline_text) > 8000:
        timeline_text = timeline_text[:8000] + "\n...[以下省略]"

    msg = client.messages.create(
        model="claude-sonnet-4-5",
        max_tokens=4096,
        messages=[{"role": "user", "content": textwrap.dedent(f"""
            以下是影片「{title}」的帶時間戳逐字稿。
            請用繁體中文生成一份完整、豐富、適合轉換成簡報的結構化報告。

            報告格式（請嚴格遵守）：

            # {title}

            ## 📌 基本資訊
            - 來源：{url}
            - 主題：（一句話描述）
            - 核心觀點：（2~3 句核心主張）

            ## 🗂 內容時間軸
            （依影片順序，列出 5~10 個主要段落，格式：「時間點 — 段落主題：內容摘要」）

            ## 💡 主要論點（簡報用）
            （5~8 個論點，每個論點包含：
            ### 論點標題
            - 說明：詳細解釋
            - 證據/案例：影片中提到的具體例子
            - 重要性：為什麼重要）

            ## 🎯 結論與行動建議
            （3~5 條具體行動建議）

            ## 💬 關鍵引用句
            （3~5 句影片中的金句或重要論述，加上時間點）

            ## 🔑 關鍵詞彙
            （10~15 個重要詞彙，附簡短說明）

            ---
            逐字稿：
            {timeline_text}
        """).strip()}],
    )

    report_content = msg.content[0].text
    report_path.write_text(report_content, encoding="utf-8")
    return {"raw": report_content}


def _generate_pptx(report_data: dict, out_dir: Path, title: str, send):
    """從報告內容生成 PPTX 簡報"""
    from pptx import Presentation
    from pptx.util import Inches, Pt, Emu
    from pptx.dml.color import RGBColor
    from pptx.enum.text import PP_ALIGN

    pptx_path = out_dir / "source_video_slides.pptx"
    if pptx_path.exists():
        send("  (快取存在，跳過 PPTX)")
        return

    raw = report_data.get("raw", "")
    slides_data = _parse_report_to_slides(raw, title)

    prs = Presentation()
    prs.slide_width  = Inches(13.33)
    prs.slide_height = Inches(7.5)

    # 顏色定義
    BG      = RGBColor(0x0f, 0x0f, 0x13)
    ACCENT  = RGBColor(0x7c, 0x3a, 0xed)
    WHITE   = RGBColor(0xff, 0xff, 0xff)
    GRAY    = RGBColor(0xb0, 0xb0, 0xc0)
    LBLUE   = RGBColor(0x93, 0xc5, 0xfd)

    blank_layout = prs.slide_layouts[6]  # 全空白

    def set_bg(slide):
        fill = slide.background.fill
        fill.solid()
        fill.fore_color.rgb = BG

    def add_textbox(slide, text, left, top, width, height,
                    size=24, bold=False, color=WHITE, align=PP_ALIGN.LEFT, wrap=True):
        txBox = slide.shapes.add_textbox(Inches(left), Inches(top), Inches(width), Inches(height))
        tf = txBox.text_frame
        tf.word_wrap = wrap
        p = tf.paragraphs[0]
        p.alignment = align
        run = p.add_run()
        run.text = text
        run.font.size = Pt(size)
        run.font.bold = bold
        run.font.color.rgb = color
        return txBox

    # ① 封面頁
    slide = prs.slides.add_slide(blank_layout)
    set_bg(slide)
    # 色塊裝飾
    bar = slide.shapes.add_shape(1, Inches(0), Inches(5.8), Inches(13.33), Inches(0.08))
    bar.fill.solid(); bar.fill.fore_color.rgb = ACCENT; bar.line.fill.background()
    add_textbox(slide, title, 0.6, 1.5, 12, 2.5, size=36, bold=True, color=WHITE, align=PP_ALIGN.LEFT)
    add_textbox(slide, "影片內容結構化報告", 0.6, 4.2, 8, 0.6, size=18, color=GRAY)

    # ② 內容頁（從報告解析）
    for s in slides_data:
        slide = prs.slides.add_slide(blank_layout)
        set_bg(slide)
        # 標題底線
        bar = slide.shapes.add_shape(1, Inches(0.5), Inches(1.55), Inches(12.33), Inches(0.05))
        bar.fill.solid(); bar.fill.fore_color.rgb = ACCENT; bar.line.fill.background()
        add_textbox(slide, s["title"], 0.5, 0.4, 12, 1.0, size=28, bold=True, color=LBLUE)
        # 內容
        body = "\n".join(f"• {pt}" for pt in s["points"]) if s["points"] else s.get("body", "")
        add_textbox(slide, body, 0.6, 1.8, 12, 5.2, size=18, color=WHITE)

    # ③ 結尾頁
    slide = prs.slides.add_slide(blank_layout)
    set_bg(slide)
    bar = slide.shapes.add_shape(1, Inches(0), Inches(3.4), Inches(13.33), Inches(0.08))
    bar.fill.solid(); bar.fill.fore_color.rgb = ACCENT; bar.line.fill.background()
    add_textbox(slide, "Thank You", 0, 2.5, 13.33, 1.5, size=40, bold=True, color=WHITE, align=PP_ALIGN.CENTER)

    prs.save(str(pptx_path))


def _parse_report_to_slides(raw: str, title: str) -> list[dict]:
    """從 Markdown 報告解析出每頁投影片的標題和要點"""
    slides = []
    current_title = ""
    current_points = []

    for line in raw.splitlines():
        line = line.strip()
        if line.startswith("## ") or line.startswith("### "):
            if current_title and current_points:
                slides.append({"title": current_title, "points": current_points[:6]})
            current_title = line.lstrip("#").strip()
            current_points = []
        elif line.startswith("- ") or line.startswith("* "):
            current_points.append(line[2:].strip())
        elif line and not line.startswith("#") and not line.startswith("---") and current_title:
            # 純文字段落也加入
            if len(line) > 10:
                current_points.append(line)

    if current_title and current_points:
        slides.append({"title": current_title, "points": current_points[:6]})

    return slides


def _mux(video_path: Path, out_dir: Path, send):
    zh_srt = out_dir / "source_video_zh.srt"
    en_srt = out_dir / "source_video_en.srt"
    out_path = out_dir / "source_video_subtitled.mkv"

    cmd = ["ffmpeg", "-y", "-i", str(video_path), "-i", str(zh_srt)]
    if en_srt.exists():
        cmd += ["-i", str(en_srt)]
    cmd += ["-map", "0:v", "-map", "0:a", "-map", "1"]
    if en_srt.exists():
        cmd += ["-map", "2"]
    cmd += ["-c:v", "copy", "-c:a", "copy", "-c:s", "srt"]
    cmd += ["-metadata:s:s:0", "language=chi", "-metadata:s:s:0", "title=繁體中文"]
    if en_srt.exists():
        cmd += ["-metadata:s:s:1", "language=eng", "-metadata:s:s:1", "title=English"]
    cmd.append(str(out_path))

    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        send(f"  警告：MKV 封裝失敗：{result.stderr[-200:]}")


# ─── Helpers ──────────────────────────────────────────────────────────────────

def _write_srt(segments, path):
    lines = []
    for i, seg in enumerate(segments, 1):
        lines.append(f"{i}\n{_fmt(seg['start'])} --> {_fmt(seg['end'])}\n{seg['text'].strip()}\n")
    path.write_text("\n".join(lines), encoding="utf-8")


def _fmt(s):
    h, m = int(s // 3600), int((s % 3600) // 60)
    sec, ms = int(s % 60), int((s % 1) * 1000)
    return f"{h:02d}:{m:02d}:{sec:02d},{ms:03d}"


def _parse_numbered(text, expected):
    lines = {}
    for line in text.strip().splitlines():
        m = re.match(r"\[(\d+)\]\s*(.*)", line.strip())
        if m:
            lines[int(m.group(1))] = m.group(2).strip()
    return [lines.get(i + 1, "") for i in range(expected)]


def _extract_youtube_id(url: str) -> str:
    patterns = [
        r"youtube\.com/watch\?v=([A-Za-z0-9_-]{11})",
        r"youtu\.be/([A-Za-z0-9_-]{11})",
        r"youtube\.com/embed/([A-Za-z0-9_-]{11})",
    ]
    for p in patterns:
        m = re.search(p, url)
        if m:
            return m.group(1)
    return ""


def _get_history() -> list[dict]:
    items = []
    for job_dir in sorted(OUTPUT_BASE.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
        if not job_dir.is_dir():
            continue
        meta_path = job_dir / "meta.json"
        if meta_path.exists():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                meta["job_id"] = job_dir.name
                items.append(meta)
            except Exception:
                pass
    return items


def srt_to_vtt(srt: str) -> str:
    vtt = re.sub(r"(\d{2}:\d{2}:\d{2}),(\d{3})", r"\1.\2", srt)
    return "WEBVTT\n\n" + vtt


def parse_srt_segments(srt: str) -> list[dict]:
    segments = []
    for block in re.split(r"\n\n+", srt.strip()):
        lines = block.strip().splitlines()
        if len(lines) >= 3:
            m = re.match(r"(\d{2}:\d{2}:\d{2}),\d+ --> (\d{2}:\d{2}:\d{2}),\d+", lines[1])
            if m:
                segments.append({"start": m.group(1), "end": m.group(2),
                                  "text": " ".join(lines[2:])})
    return segments


def markdown_to_html(md: str) -> str:
    html = ""
    for line in md.splitlines():
        if line.startswith("## "):
            html += f"<h2>{line[3:]}</h2>\n"
        elif line.startswith("# "):
            html += f"<h1>{line[2:]}</h1>\n"
        elif line.startswith(("- ", "* ")):
            html += f"<li>{line[2:]}</li>\n"
        elif line.strip() == "---":
            html += "<hr>\n"
        elif line.strip():
            line = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", line)
            html += f"<p>{line}</p>\n"
    return html


@app.template_filter("report_exists")
def report_exists_filter(job_id: str) -> bool:
    return (OUTPUT_BASE / job_id / "source_video_report.md").exists()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    print(f"[啟動] http://localhost:{port}")
    app.run(debug=False, host="0.0.0.0", port=port, threaded=True)
