import os, re, json, sqlite3, threading, shutil, logging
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
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL, finished_at TEXT DEFAULT ''
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS models (
            id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL, repo_id TEXT NOT NULL,
            model_name TEXT NOT NULL, revision TEXT NOT NULL, tags TEXT NOT NULL DEFAULT '[]',
            path TEXT NOT NULL, files_count INTEGER DEFAULT 0, size_bytes INTEGER DEFAULT 0,
            created_at TEXT NOT NULL, UNIQUE(source, repo_id, revision)
        )""")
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
        if len(parts) >= 4 and parts[2] in ("tree", "blob"):
            revision = "/".join(parts[3:]) or "main"
        return "huggingface", repo, revision, repo.split("/")[-1]
    if host in ("modelscope.cn", "www.modelscope.cn"):
        # Supported forms: /models/org/name, /models/org/name/files, /models/org/name/tree/revision
        if len(parts) >= 3 and parts[0] == "models":
            repo = "/".join(parts[1:3])
            revision = "master"
            if len(parts) >= 5 and parts[3] in ("tree", "blob"):
                revision = "/".join(parts[4:]) or "master"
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

def download_job(job_id):
    with db() as c:
        row = c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if not row:
        return
    target = Path(row["target"])
    try:
        update_job(job_id, status="downloading", message="正在连接模型仓库")
        target.mkdir(parents=True, exist_ok=True)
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
            kwargs = dict(model_id=row["repo_id"], revision=row["revision"],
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
        update_job(job_id, status="completed", message=f"下载完成：{count} 个文件，{size/1024**3:.2f} GiB",
                   finished_at=now())
    except Exception as e:
        log.exception("Download job %s failed", job_id)
        update_job(job_id, status="failed", message=f"{type(e).__name__}: {str(e)[:700]}")

class DownloadRequest(BaseModel):
    url: str = Field(min_length=8, max_length=2000)
    revision: str | None = Field(default=None, max_length=300)
    tags: list[str] = Field(default_factory=list, max_length=30)

def startup():
    init_db()
    with db() as c:
        ids = [r["id"] for r in c.execute("SELECT id FROM jobs WHERE status='queued'")]
    for job_id in ids:
        pool.submit(download_job, job_id)

@app.get("/", response_class=HTMLResponse)
def home():
    return HTML

@app.post("/api/download")
def create_download(req: DownloadRequest):
    try:
        source, repo, parsed_revision, name = parse_model_url(req.url)
        revision = (req.revision or parsed_revision).strip()
        if not revision or revision.startswith("/") or ".." in revision.split("/"):
            raise ValueError("版本号无效")
        tags = sorted({t.strip()[:40] for t in req.tags if t.strip()})[:30]
        target = model_target(source, repo, revision)
    except ValueError as e:
        raise HTTPException(400, str(e))
    with db() as c:
        existing = c.execute("SELECT id,status FROM jobs WHERE source=? AND repo_id=? AND revision=? AND status IN ('queued','downloading')",
                             (source, repo, revision)).fetchone()
        if existing:
            return {"id": existing["id"], "status": existing["status"], "duplicate": True}
        cur = c.execute("""INSERT INTO jobs(source,repo_id,revision,model_name,tags,status,message,target,created_at,updated_at)
            VALUES(?,?,?,?,?,'queued','等待下载',?,?,?)""",
            (source, repo, name, revision, json.dumps(tags, ensure_ascii=False), str(target), now(), now()))
        job_id = cur.lastrowid
    pool.submit(download_job, job_id)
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
    pool.submit(download_job, job_id)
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
async function refresh(){try{
let js=await api('/api/jobs');document.getElementById('jobs').innerHTML=js.map(j=>`<tr><td><b>${esc(j.model_name)}</b><div class="muted url">${esc(j.repo_id)}</div><small class="muted">#${j.id}</small></td><td>${esc(j.source)}<div class="muted">${esc(j.revision)}</div></td><td class="${esc(j.status)}">${esc(j.status)}<div class="muted">${esc(j.message)}</div><div>${(j.tags||[]).map(t=>`<span class="pill">${esc(t)}</span>`).join('')}</div></td><td>${j.status==='failed'?`<button class="secondary" onclick="retry(${j.id})">重试</button>`:'—'}</td></tr>`).join('')||'<tr><td colspan="4" class="empty">暂无下载任务</td></tr>';
if(tab==='models'){let ms=await api('/api/models');document.getElementById('models').innerHTML=ms.map(m=>`<tr><td><b>${esc(m.model_name)}</b><div class="muted url">${esc(m.repo_id)}</div><small class="muted">${esc(m.path)}</small></td><td>${esc(m.source)}<div class="muted">${esc(m.revision)}</div></td><td>${m.files_count} 个文件<div class="muted">${(m.size_bytes/1024**3).toFixed(2)} GiB</div></td><td>${(m.tags||[]).map(t=>`<span class="pill">${esc(t)}</span>`).join('')}</td></tr>`).join('')||'<tr><td colspan="4" class="empty">模型库为空</td></tr>'}
}catch(e){console.error(e)}}
refresh();setInterval(refresh,4000);
</script></body></html>"""

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host=os.getenv("HOST", "0.0.0.0"), port=int(os.getenv("PORT", "8000")))
