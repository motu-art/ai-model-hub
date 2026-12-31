import os, re, json, time, multiprocessing, sqlite3, threading, shutil, logging
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse, unquote
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

DATA_DIR = Path(os.getenv("DATA_DIR", "/data"))
MODELS_DIR = Path(os.getenv("MODELS_DIR", "/models"))
DB_PATH = DATA_DIR / "hub.sqlite3"
DATA_DIR.mkdir(parents=True, exist_ok=True)
MODELS_DIR.mkdir(parents=True, exist_ok=True)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("model-hub")
@asynccontextmanager
async def lifespan(app):
    startup()
    yield

app = FastAPI(title="AI Model Hub", version="1.0.0", lifespan=lifespan)
pool = ThreadPoolExecutor(max_workers=max(1, int(os.getenv("MAX_DOWNLOADS", "2"))))
lock = threading.Lock()
progress_stop = threading.Event()
active = {}  # job_id -> running download Process, so /pause can terminate it

def db():
    c = sqlite3.connect(DB_PATH, timeout=30)
    c.row_factory = sqlite3.Row
    return c

def init_db():
    with db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL, repo_id TEXT NOT NULL,
            revision TEXT NOT NULL, model_name TEXT NOT NULL, tags TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL, message TEXT DEFAULT '', target TEXT NOT NULL,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL, finished_at TEXT DEFAULT '',
            original_url TEXT NOT NULL DEFAULT '',
            started_at TEXT NOT NULL DEFAULT '', progress_bytes INTEGER NOT NULL DEFAULT 0,
            total_bytes INTEGER NOT NULL DEFAULT 0, speed_bps REAL NOT NULL DEFAULT 0
        )""")
        # Older databases predate the progress/traceability columns.
        cols = {r["name"] for r in c.execute("PRAGMA table_info(jobs)")}
        for name, ddl in (
            ("original_url", "ALTER TABLE jobs ADD COLUMN original_url TEXT NOT NULL DEFAULT ''"),
            ("started_at", "ALTER TABLE jobs ADD COLUMN started_at TEXT NOT NULL DEFAULT ''"),
            ("progress_bytes", "ALTER TABLE jobs ADD COLUMN progress_bytes INTEGER NOT NULL DEFAULT 0"),
            ("total_bytes", "ALTER TABLE jobs ADD COLUMN total_bytes INTEGER NOT NULL DEFAULT 0"),
            ("speed_bps", "ALTER TABLE jobs ADD COLUMN speed_bps REAL NOT NULL DEFAULT 0"),
        ):
            if name not in cols:
                c.execute(ddl)
        c.execute("""CREATE TABLE IF NOT EXISTS models (
            id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL, repo_id TEXT NOT NULL,
            model_name TEXT NOT NULL, revision TEXT NOT NULL, tags TEXT NOT NULL DEFAULT '[]',
            path TEXT NOT NULL, files_count INTEGER DEFAULT 0, size_bytes INTEGER DEFAULT 0,
            created_at TEXT NOT NULL, UNIQUE(source, repo_id, revision)
        )""")
        # v0 bug: the jobs INSERT wrote the model name into the revision column (and the
        # revision into model_name), so downloads asked for the model name as a revision
        # and 404ed. Swap those stored values back exactly once, guarded by user_version.
        if c.execute("PRAGMA user_version").fetchone()[0] < 1:
            c.execute("UPDATE jobs SET model_name=revision, revision=model_name")
            c.execute("UPDATE models SET model_name=revision, revision=model_name")
            c.execute("PRAGMA user_version=1")
        # A process restart must not leave jobs permanently marked as running.
        c.execute("UPDATE jobs SET status='queued', message='服务重启，已重新排队（下载器将复用已有文件）', updated_at=? WHERE status='downloading'",
                  (now(),))

def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")

def safe_part(s):
    s = unquote(str(s or "")).strip()
    s = re.sub(r"[^A-Za-z0-9._-]+", "_", s)
    s = s.strip("._-")
    if not s or s in (".", ".."):
        raise ValueError("无效的路径名称")
    return s[:120]

def parse_model_url(raw):
    raw = raw.strip()
    if not raw:
        raise ValueError("请粘贴模型链接")
    if "://" not in raw:
        raw = "https://" + raw
    u = urlparse(raw)
    host = (u.hostname or "").lower()
    parts = [unquote(x) for x in u.path.split("/") if x]
    if host in ("huggingface.co", "www.huggingface.co"):
        if len(parts) < 2:
            raise ValueError("Hugging Face 链接应类似 https://huggingface.co/Qwen/Qwen2.5-7B-Instruct")
        repo = "/".join(parts[:2])
        revision = "main"
        # For /tree/{rev} and /blob/{rev}/file URLs the revision is only the first path
        # segment; anything after it is a subfolder or file name, never part of the revision.
        if len(parts) >= 4 and parts[2] in ("tree", "blob"):
            revision = parts[3] or "main"
        return "huggingface", repo, revision, repo.split("/")[-1]
    if host in ("modelscope.cn", "www.modelscope.cn"):
        # Supported forms: /models/org/name, /models/org/name/files,
        # /models/org/name/tree/{rev} and /models/org/name/blob/{rev}/file
        if len(parts) >= 3 and parts[0] == "models":
            repo = "/".join(parts[1:3])
            revision = "master"
            if len(parts) >= 5 and parts[3] in ("tree", "blob"):
                revision = parts[4] or "master"
            return "modelscope", repo, revision, repo.split("/")[-1]
        raise ValueError("魔搭链接应类似 https://modelscope.cn/models/Qwen/Qwen2.5-7B-Instruct")
    raise ValueError("暂时只支持 huggingface.co 和 modelscope.cn 的模型链接")

def model_target(source, repo, revision):
    # Keep source/repository/revision separate; never let URL values escape MODELS_DIR.
    bits = [safe_part(x) for x in repo.split("/")]
    rev = safe_part(revision.replace("/", "__"))
    return MODELS_DIR.joinpath(source, *bits, rev)

def update_job(job_id, **fields):
    fields["updated_at"] = now()
    keys = ", ".join(f"{k}=?" for k in fields)
    with db() as c:
        c.execute(f"UPDATE jobs SET {keys} WHERE id=?", (*fields.values(), job_id))

def scan_size(path):
    count, size = 0, 0
    for p in Path(path).rglob("*"):
        if p.is_file():
            try:
                count += 1
                size += p.stat().st_size
            except OSError:
                pass
    return count, size

def fmt_size(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024

def fetch_total_size(source, repo_id, revision):
    """Best-effort total repo size in bytes; 0 means unknown (UI shows an indeterminate bar)."""
    try:
        if source == "huggingface":
            from huggingface_hub import HfApi
            info = HfApi(token=os.getenv("HF_TOKEN") or None).repo_info(
                repo_id=repo_id, revision=revision, files_metadata=True)
            return sum(s.size or 0 for s in (info.siblings or []))
        # modelscope >= 1.19 renamed ModelApi to HubApi; support both.
        try:
            from modelscope.hub.api import HubApi
            api = HubApi()
        except ImportError:
            from modelscope.hub.api import ModelApi
            api = ModelApi()
        files = api.get_model_files(model_id=repo_id, revision=revision)
        if isinstance(files, str):
            return 0
        if isinstance(files, dict):
            files = ((files.get("Data") or {}).get("Files")) or []
        total = 0
        for f in files or []:
            tree = f.get("Type") if isinstance(f, dict) else getattr(f, "Type", None)
            size = (f.get("Size") if isinstance(f, dict) else getattr(f, "Size", 0)) or 0
            if tree != "tree":
                total += int(size)
        return total
    except Exception:
        log.exception("Failed to fetch repo size for %s/%s", source, repo_id)
        return 0

def progress_tick(samples):
    """One watcher pass: scan downloading targets, store size + smoothed speed.

    `samples` maps job_id -> (bytes, timestamp, speed) across ticks.
    """
    with db() as c:
        rows = c.execute("SELECT id, target FROM jobs WHERE status='downloading'").fetchall()
    active = set()
    for row in rows:
        job_id = row["id"]
        active.add(job_id)
        _, size = scan_size(row["target"])
        ts = time.monotonic()
        prev = samples.get(job_id)
        if prev and ts > prev[1]:
            inst = max(0.0, (size - prev[0]) / (ts - prev[1]))
            speed = inst if prev[2] <= 0 else prev[2] * 0.5 + inst * 0.5
        else:
            speed = 0.0
        samples[job_id] = (size, ts, speed)
        update_job(job_id, progress_bytes=size, speed_bps=speed)
    return {k: v for k, v in samples.items() if k in active}

def progress_watcher():
    samples = {}
    while not progress_stop.is_set():
        try:
            samples = progress_tick(samples)
        except Exception:
            log.exception("Progress watcher tick failed")
        progress_stop.wait(2)

def download_job(job_id):
    with db() as c:
        row = c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if not row:
        return
    target = Path(row["target"])
    # Claim the job; a concurrent pause or another worker may have beaten us to it.
    with db() as c:
        cur = c.execute("""UPDATE jobs SET status='downloading', message='正在连接模型仓库',
            updated_at=?, started_at=?, progress_bytes=0, total_bytes=0, speed_bps=0
            WHERE id=? AND status='queued'""", (now(), now(), job_id))
    if not cur.rowcount:
        return
    try:
        target.mkdir(parents=True, exist_ok=True)
        total = fetch_total_size(row["source"], row["repo_id"], row["revision"])
        update_job(job_id, total_bytes=total,
                   message=f"正在下载（仓库共 {fmt_size(total)}）" if total else "正在下载（仓库大小未知）")
        if row["source"] == "huggingface":
            from huggingface_hub import snapshot_download
            token = os.getenv("HF_TOKEN") or None
            endpoint = os.getenv("HF_ENDPOINT") or None
            kwargs = dict(repo_id=row["repo_id"], revision=row["revision"],
                          local_dir=str(target), token=token, resume_download=True)
            if endpoint:
                kwargs["endpoint"] = endpoint
            snapshot_download(**kwargs)
        else:
            from modelscope import snapshot_download
            token = os.getenv("MODELSCOPE_TOKEN") or None
            # local_dir keeps the resulting repository in our predictable NAS folder.
            kwargs = dict(model_id=row["repo_id"], revision=row["revision"] or "master",
                          cache_dir=str(DATA_DIR / "modelscope-cache"), local_dir=str(target))
            if token:
                kwargs["token"] = token
            snapshot_download(**kwargs)
        count, size = scan_size(target)
        tags = row["tags"] or "[]"
        with db() as c:
            c.execute("""INSERT INTO models(source,repo_id,model_name,revision,tags,path,files_count,size_bytes,created_at)
                VALUES(?,?,?,?,?,?,?,?,?)
                ON CONFLICT(source,repo_id,revision) DO UPDATE SET
                tags=excluded.tags,path=excluded.path,files_count=excluded.files_count,
                size_bytes=excluded.size_bytes""",
                (row["source"], row["repo_id"], row["model_name"], row["revision"],
                 tags, str(target), count, size, now()))
        # Conditional so a pause that lands at the last second keeps status='paused'
        # (the files are complete; resume just verifies and finishes quickly).
        with db() as c:
            c.execute("""UPDATE jobs SET status='completed', message=?, finished_at=?, updated_at=?,
                progress_bytes=?, total_bytes=?, speed_bps=0
                WHERE id=? AND status='downloading'""",
                (f"下载完成：{count} 个文件，{fmt_size(size)}", now(), now(), size, size, job_id))
    except Exception as e:
        log.exception("Download job %s failed", job_id)
        with db() as c:
            c.execute("""UPDATE jobs SET status='failed', message=?, updated_at=?, speed_bps=0
                WHERE id=? AND status='downloading'""", (f"{type(e).__name__}: {str(e)[:700]}", now(), job_id))

def schedule_download(job_id):
    pool.submit(spawn_download, job_id)

def spawn_download(job_id):
    """Run one download in a subprocess so /pause can terminate it mid-flight.

    The scheduler thread holds a MAX_DOWNLOADS slot while joining; killing the
    child on pause ends the join and frees the slot immediately.
    """
    p = multiprocessing.get_context("spawn").Process(target=download_job, args=(job_id,), daemon=True)
    p.start()
    with lock:
        active[job_id] = p
    try:
        p.join()
    finally:
        with lock:
            active.pop(job_id, None)
        # A killed/crashed child cannot write its own status; if the row still says
        # downloading, the child died without reaching the handlers above.
        with db() as c:
            c.execute("UPDATE jobs SET status='failed', message='下载进程异常退出', updated_at=? WHERE id=? AND status='downloading'",
                      (now(), job_id))

class DownloadRequest(BaseModel):
    url: str = Field(min_length=8, max_length=2000)
    revision: str | None = Field(default=None, max_length=300)
    tags: list[str] = Field(default_factory=list, max_length=30)

def startup():
    init_db()
    threading.Thread(target=progress_watcher, daemon=True, name="progress-watcher").start()
    with db() as c:
        ids = [r["id"] for r in c.execute("SELECT id FROM jobs WHERE status='queued'")]
    for job_id in ids:
        schedule_download(job_id)

@app.get("/", response_class=HTMLResponse)
def home():
    return HTML

@app.post("/api/download")
def create_download(req: DownloadRequest):
    try:
        source, repo, parsed_revision, name = parse_model_url(req.url)
        # Revision must stay independent of the model ID:
        # user input > revision parsed from the URL > platform default (HF: main, ModelScope: master).
        user_revision = (req.revision or "").strip()
        if source == "modelscope":
            revision = user_revision or parsed_revision or "master"
            # A model name must never be sent to ModelScope as a revision (it 404s).
            if revision == repo.split("/")[-1]:
                revision = "master"
        else:
            revision = user_revision or parsed_revision or "main"
        if not revision or revision.startswith("/") or ".." in revision.split("/"):
            raise ValueError("版本号无效")
        tags = sorted({t.strip()[:40] for t in req.tags if t.strip()})[:30]
        target = model_target(source, repo, revision)
        log.info("Download request: source=%s, repo=%s, revision=%s", source, repo, revision)
    except ValueError as e:
        raise HTTPException(400, str(e))
    with db() as c:
        existing = c.execute("SELECT id,status FROM jobs WHERE source=? AND repo_id=? AND revision=? AND status IN ('queued','downloading')",
                             (source, repo, revision)).fetchone()
        if existing:
            return {"id": existing["id"], "status": existing["status"], "duplicate": True}
        cur = c.execute("""INSERT INTO jobs(source,repo_id,revision,model_name,tags,status,message,target,created_at,updated_at,original_url)
            VALUES(?,?,?,?,?,'queued','等待下载',?,?,?,?)""",
            (source, repo, revision, name, json.dumps(tags, ensure_ascii=False), str(target), now(), now(), req.url))
        job_id = cur.lastrowid
    schedule_download(job_id)
    return {"id": job_id, "status": "queued", "duplicate": False}

@app.get("/api/jobs")
def jobs():
    with db() as c:
        rows = c.execute("SELECT * FROM jobs ORDER BY id DESC LIMIT 100").fetchall()
    return [dict(r) | {"tags": json.loads(r["tags"] or "[]")} for r in rows]

@app.get("/api/models")
def models():
    with db() as c:
        rows = c.execute("SELECT * FROM models ORDER BY model_name, created_at DESC").fetchall()
    return [dict(r) | {"tags": json.loads(r["tags"] or "[]")} for r in rows]

@app.patch("/api/models/{model_id}")
def edit_model(model_id: int, body: dict):
    tags = body.get("tags", [])
    if not isinstance(tags, list) or len(tags) > 30:
        raise HTTPException(400, "tags 必须是最多 30 个标签的数组")
    tags = sorted({str(t).strip()[:40] for t in tags if str(t).strip()})
    with db() as c:
        cur = c.execute("UPDATE models SET tags=? WHERE id=?", (json.dumps(tags, ensure_ascii=False), model_id))
        if not cur.rowcount:
            raise HTTPException(404, "模型记录不存在")
    return {"ok": True}

@app.post("/api/jobs/{job_id}/retry")
def retry(job_id: int):
    with db() as c:
        row = c.execute("SELECT status FROM jobs WHERE id=?", (job_id,)).fetchone()
        if not row:
            raise HTTPException(404, "任务不存在")
        if row["status"] not in ("failed",):
            raise HTTPException(409, "只有失败任务可以重试")
        c.execute("UPDATE jobs SET status='queued',message='手动重试',updated_at=?,finished_at='' WHERE id=?", (now(), job_id))
    schedule_download(job_id)
    return {"ok": True}

@app.post("/api/jobs/{job_id}/pause")
def pause(job_id: int):
    with db() as c:
        cur = c.execute("UPDATE jobs SET status='paused', message='已暂停（文件已保留，可继续）', updated_at=? WHERE id=? AND status='downloading'",
                        (now(), job_id))
        if not cur.rowcount:
            row = c.execute("SELECT status FROM jobs WHERE id=?", (job_id,)).fetchone()
            raise HTTPException(404 if not row else 409,
                                 "任务不存在" if not row else f"当前状态 {row['status']} 不可暂停")
    # Status was claimed first; the child's own final write is conditional on
    # status='downloading' and therefore cannot overwrite 'paused'.
    with lock:
        proc = active.get(job_id)
    if proc and proc.is_alive():
        proc.terminate()
        proc.join(10)
        if proc.is_alive():
            proc.kill()
    return {"ok": True}

@app.post("/api/jobs/{job_id}/resume")
def resume_job(job_id: int):
    with db() as c:
        cur = c.execute("UPDATE jobs SET status='queued', message='已继续，等待调度', updated_at=? WHERE id=? AND status='paused'",
                        (now(), job_id))
        if not cur.rowcount:
            row = c.execute("SELECT status FROM jobs WHERE id=?", (job_id,)).fetchone()
            raise HTTPException(404 if not row else 409,
                                "任务不存在" if not row else f"当前状态 {row['status']} 不可继续")
    schedule_download(job_id)
    return {"ok": True}

@app.get("/api/health")
def health():
    return {"ok": True, "models_dir": str(MODELS_DIR)}

HTML = r"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>AI Model Hub</title>
<style>
:root{color-scheme:dark;--bg:#0b1020;--panel:#141c2e;--line:#27334a;--muted:#91a0b8;--text:#edf3ff;--blue:#79a9ff;--green:#5dd6a0}
*{box-sizing:border-box}body{margin:0;background:linear-gradient(145deg,#0b1020,#101a2c);color:var(--text);font:14px system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:1100px;margin:38px auto;padding:0 20px}.top{display:flex;justify-content:space-between;align-items:center;margin-bottom:24px}
h1{font-size:25px;margin:0}h2{font-size:17px;margin:0 0 16px}.muted{color:var(--muted)}.panel{background:#141c2eee;border:1px solid var(--line);border-radius:15px;padding:20px;margin-bottom:18px;box-shadow:0 12px 35px #0002}
input{width:100%;background:#0d1525;border:1px solid #34435d;color:var(--text);padding:12px;border-radius:9px;outline:none}
input:focus{border-color:var(--blue)}label{display:block;color:#b9c6da;margin:13px 0 7px}
button{border:0;background:#6c9eff;color:#071225;font-weight:700;padding:11px 18px;border-radius:9px;cursor:pointer;margin-top:14px}button.secondary{background:#263650;color:#dce8ff;padding:7px 11px;margin:0}
.row{display:grid;grid-template-columns:1fr 1fr;gap:14px}.hint{font-size:12px;color:var(--muted);margin-top:7px}
table{width:100%;border-collapse:collapse}th,td{text-align:left;padding:12px 9px;border-bottom:1px solid var(--line);vertical-align:top}th{color:var(--muted);font-weight:600;font-size:12px}
.pill{display:inline-block;padding:4px 8px;border-radius:20px;background:#253650;color:#bcd2f5;font-size:11px;margin:2px}.completed{color:var(--green)}.failed{color:#ff9d9d}.downloading{color:#ffd17c}
.tabs{display:flex;gap:8px;margin-bottom:14px}.tabs button{margin:0}.tabs button.active{background:#6c9eff;color:#071225}
.empty{padding:25px;text-align:center;color:var(--muted)}.url{word-break:break-all}
.queued{color:#9db4d8}.paused{color:#9db4d8}.bar{height:9px;background:#1a2438;border-radius:6px;overflow:hidden;margin:8px 0 4px;max-width:420px}
.fill{height:100%;background:linear-gradient(90deg,#3f7bff,#5dd6a0);transition:width .6s ease}
.bar.indet .fill{width:35%;animation:indet 1.1s infinite ease-in-out}
@keyframes indet{0%{margin-left:-35%}100%{margin-left:100%}}.bar.fail .fill{background:#c96a6a}
.detail{font-size:12px;color:var(--muted)}.queued-blink{animation:blink 1.4s infinite}@keyframes blink{50%{opacity:.4}}
@media(max-width:700px){main{margin:20px auto}.row{grid-template-columns:1fr}.panel{padding:15px}table{font-size:12px}th,td{padding:9px 5px}.hide-mobile{display:none}}
</style></head><body><main>
<div class="top"><div><h1>AI Model Hub</h1><div class="muted">Hugging Face · ModelScope · NAS 模型仓库</div></div><span class="pill">SELF-HOSTED</span></div>
<section class="panel"><h2>添加模型下载</h2>
<label>模型链接</label><input id="url" placeholder="粘贴 Hugging Face 或魔搭模型链接，例如 https://huggingface.co/Qwen/Qwen2.5-7B-Instruct">
<div class="row"><div><label>版本 / Revision（可选）</label><input id="revision" placeholder="自动识别，默认 main / master"></div>
<div><label>标签（逗号分隔）</label><input id="tags" placeholder="LLM, Qwen, 7B, Chat"></div></div>
<div class="hint">支持仓库主页链接及 /tree/{revision} 链接。版本会独立存储，不覆盖其他版本。</div>
<button onclick="submitJob()">提交下载</button><span id="notice" class="hint" style="margin-left:12px"></span>
</section>
<section class="panel"><div class="tabs"><button id="jobsTab" class="active" onclick="showTab('jobs')">下载任务</button><button id="modelsTab" class="secondary" onclick="showTab('models')">模型库</button></div>
<div id="jobsView"><table><thead><tr><th>ID / 模型</th><th>来源 / 版本</th><th>状态</th><th>操作</th></tr></thead><tbody id="jobs"></tbody></table></div>
<div id="modelsView" hidden><table><thead><tr><th>模型</th><th>来源 / 版本</th><th>文件</th><th>标签</th></tr></thead><tbody id="models"></tbody></table></div>
</section><div class="hint">提示：下载任务在服务端后台执行。关闭浏览器不会中断下载。</div>
</main><script>
let tab='jobs';
function esc(s){return String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
async function api(url,opt){let r=await fetch(url,opt);let d=await r.json();if(!r.ok)throw Error(d.detail||'请求失败');return d}
async function submitJob(){let notice=document.getElementById('notice');notice.textContent='正在提交…';try{
let d=await api('/api/download',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({url:document.getElementById('url').value,revision:document.getElementById('revision').value||null,tags:document.getElementById('tags').value.split(',').map(x=>x.trim()).filter(Boolean)})});
notice.textContent=d.duplicate?'相同版本已有下载任务':'任务已加入队列';document.getElementById('url').value='';refresh();
}catch(e){notice.textContent=e.message}}
function showTab(t){tab=t;document.getElementById('jobsView').hidden=t!=='jobs';document.getElementById('modelsView').hidden=t!=='models';document.getElementById('jobsTab').className=t==='jobs'?'active':'secondary';document.getElementById('modelsTab').className=t==='models'?'active':'secondary';refresh()}
async function retry(id){try{await api('/api/jobs/'+id+'/retry',{method:'POST'});refresh()}catch(e){alert(e.message)}}
async function pause(id){try{await api('/api/jobs/'+id+'/pause',{method:'POST'});refresh()}catch(e){alert(e.message)}}
async function resume(id){try{await api('/api/jobs/'+id+'/resume',{method:'POST'});refresh()}catch(e){alert(e.message)}}
function fmtBytes(b){b=Number(b)||0;if(b<1)return '0 B';const u=['B','KB','MB','GB','TB','PB'];let i=0;while(b>=1024&&i<u.length-1){b/=1024;i++}return (i===0?b.toFixed(0):b.toFixed(1))+' '+u[i]}
function elapsed(iso){if(!iso)return '';const ms=Date.now()-new Date(iso).getTime();if(!(ms>=0))return '';const s=Math.floor(ms/1000),m=Math.floor(s/60),h=Math.floor(m/60);return h?`${h} 小时 ${m%60} 分`:(m?`${m} 分 ${s%60} 秒`:`${s} 秒`)}
function progressHtml(j){
if(j.status==='downloading'||j.status==='paused'){
const known=j.total_bytes>0,pct=known?Math.min(99,j.progress_bytes/j.total_bytes*100):0;
const cls='bar'+(known?'':(j.status==='downloading'?' indet':''));
const bar=`<div class="${cls}">${known?`<div class="fill" style="width:${pct.toFixed(1)}%"></div>`:'<div class="fill"></div>'}</div>`;
const info=[known?`${fmtBytes(j.progress_bytes)} / ${fmtBytes(j.total_bytes)}（${pct.toFixed(1)}%）`:`已下载 ${fmtBytes(j.progress_bytes)}`];
if(j.status==='downloading'){if(j.speed_bps>0)info.push(fmtBytes(j.speed_bps)+'/s');const e=elapsed(j.started_at);if(e)info.push('已运行 '+e)}
return bar+`<div class="detail">${info.join(' · ')}</div>`}
if(j.status==='failed'&&j.total_bytes>0&&j.progress_bytes>0){const pct=Math.min(100,j.progress_bytes/j.total_bytes*100).toFixed(1);
return `<div class="bar fail"><div class="fill" style="width:${pct}%"></div></div><div class="detail">已下载 ${fmtBytes(j.progress_bytes)} / ${fmtBytes(j.total_bytes)}（${pct}%）</div>`}
return ''}
function jobRow(j){const prog=progressHtml(j),tags=(j.tags||[]).map(t=>`<span class="pill">${esc(t)}</span>`).join('');
return `<tr><td><b>${esc(j.model_name)}</b><div class="muted url">${esc(j.repo_id)}</div><small class="muted">#${j.id}</small></td><td>${esc(j.source)}<div class="muted">${esc(j.revision)}</div></td><td class="${esc(j.status)}"><span${j.status==='queued'?' class="queued-blink"':''}>${esc(j.status)}</span>${prog}<div class="muted">${esc(j.message)}</div><div>${tags}</div></td><td>${j.status==='failed'?`<button class="secondary" onclick="retry(${j.id})">重试</button>`:j.status==='downloading'?`<button class="secondary" onclick="pause(${j.id})">暂停</button>`:j.status==='paused'?`<button class="secondary" onclick="resume(${j.id})">继续</button>`:'—'}</td></tr>`}
async function refresh(){try{
let js=await api('/api/jobs');document.getElementById('jobs').innerHTML=js.map(jobRow).join('')||'<tr><td colspan="4" class="empty">暂无下载任务</td></tr>';
if(tab==='models'){let ms=await api('/api/models');document.getElementById('models').innerHTML=ms.map(m=>`<tr><td><b>${esc(m.model_name)}</b><div class="muted url">${esc(m.repo_id)}</div><small class="muted">${esc(m.path)}</small></td><td>${esc(m.source)}<div class="muted">${esc(m.revision)}</div></td><td>${m.files_count} 个文件<div class="muted">${(m.size_bytes/1024**3).toFixed(2)} GiB</div></td><td>${(m.tags||[]).map(t=>`<span class="pill">${esc(t)}</span>`).join('')}</td></tr>`).join('')||'<tr><td colspan="4" class="empty">模型库为空</td></tr>'}
}catch(e){console.error(e)}}
refresh();setInterval(refresh,3000);
</script></body></html>"""

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host=os.getenv("HOST", "0.0.0.0"), port=int(os.getenv("PORT", "8000")))
