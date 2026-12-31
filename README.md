# AI Model Hub

Self-hosted web app for downloading and version-managing AI/LLM models from **Hugging Face** and **ModelScope** to your NAS. One Docker container — FastAPI + SQLite + built-in web UI: paste a model URL and it downloads in the background, with live progress, pause/resume and resumable transfers.

## Features
- Paste a model repo URL — platform, repo ID and default revision are auto-detected (Hugging Face: `main`, ModelScope: `master`)
- Optional manual revision (branch / tag / commit)
- Background job queue — closing the browser never interrupts a download
- Live progress while downloading: progress bar, downloaded bytes, percentage, speed, elapsed time
- Pause a running download; resume picks up from where it stopped, never re-downloading completed files
- Retry failed jobs; queued jobs are re-enqueued automatically after a restart
- Files organized as `source/org/model/revision`
- SQLite tracks jobs, revisions, tags, file counts and total sizes
- Multiple revisions of the same repo stored side by side

## Deploy on Synology DSM
1. Create a shared folder `AI-Models` on the NAS.
2. Put this project at e.g. `/volume1/docker/ai-model-hub`.
3. Check that the `/volume1/AI-Models` path in `compose.yaml` matches your NAS.
4. DSM **Container Manager → Project → Create**, select the project folder and build/start.
5. Open `http://NAS_IP:8080` in a browser.

Or via SSH from the project directory:
```bash
docker compose up -d --build
docker compose logs -f
```

## Supported URL forms
- `https://huggingface.co/Qwen/Qwen2.5-7B-Instruct`
- `https://huggingface.co/org/model/tree/main`
- `https://modelscope.cn/models/Qwen/Qwen2.5-7B-Instruct`
- `https://modelscope.cn/models/org/model/tree/master`

Default revisions: Hugging Face `main`, ModelScope `master`. To fetch a specific branch/tag/commit, fill in the Revision field — each revision is stored in its own directory.

## Storage layout
```text
AI-Models/
  huggingface/
    Qwen/
      Qwen2.5-7B-Instruct/
        main/
  modelscope/
    Qwen/
      Qwen2.5-7B-Instruct/
        master/
```

The database lives at `data/hub.sqlite3` inside the project directory; model files go to the NAS shared folder. Removing the container does not remove models or the database; removing the project directory does remove the database — back up `data/` first.

## Resumable downloads
Downloads are performed by the `huggingface_hub` / `modelscope` SDKs, which provide file-level caching and resume. Click "Retry" after a failure, or let a container restart re-enqueue queued jobs — existing/cached files are reused. Byte-level resume depends on each SDK, server Range support and network conditions; not every source can resume from an arbitrary offset.

### Pause & resume
"Pause" terminates that job's download process; completed files stay in the target directory. "Resume" re-schedules the job and the SDK continues from the files already on disk — completed files are not downloaded again. If a job happened to finish right as you paused it, resuming just verifies and marks it completed. When the total repo size cannot be fetched, the progress bar falls back to an animated bar showing downloaded bytes and speed.

## Auth & networking
- Public models usually need no token.
- For private or gated models, set `HF_TOKEN` / `MODELSCOPE_TOKEN` in the compose environment.
- Where huggingface.co is hard to reach, set `HF_ENDPOINT=https://hf-mirror.com`; mirror availability and freshness depend on the mirror service.
- Run it on a trusted LAN only. There is no built-in login, HTTPS or public-exposure protection — do not expose it directly to the Internet.

## Current scope
Runnable MVP: downloads, job list, pause/resume, retry, per-revision directories, tag records and live download progress. Tags can be set at submission time; in-page tag editing in the model library, job cancellation, model deletion/moving, automatic model-card metadata parsing, download rate limiting and multi-user permissions are candidates for a next release.

## Building & pushing the image
```bash
make build   # build and tag registry.motu.art/motu/ai-model-hub:YYYYMMDD and :latest
make push    # push both tags (latest always points at the newest build)
make save    # export as dist/ai-model-hub_YYYYMMDD_amd64.tar.gz (offline distribution)
make up      # docker compose up (local dev / deployment)
make logs    # follow service logs
```
Image versions use the build date (e.g. `20261231`); `latest` is updated on every push. Images are built for `linux/amd64` so they run natively on x86_64 Synology NAS. On an Apple Silicon Mac, Docker builds through QEMU/Rosetta, which is noticeably slower. Where docker.io is unreachable, the Makefile resolves the `python:3.11-slim` base image through the DaoCloud mirror (`docker.m.daocloud.io`, same content); if your network can reach docker.io directly, set `BASE_CONTEXT` to empty in the Makefile.

## License
[MIT](LICENSE)
