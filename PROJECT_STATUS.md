# EdgeStream AI Project Status

## Milestone 0 — Repository and environment assessment

**Current milestone:** Milestone 0 complete; Milestone 1 partially implemented and verified with mocked FFmpeg output.

### Existing implementation

- `origin-server/` contains a FastAPI origin with SQLite metadata, an admin upload page, upload/job routes, a background FFmpeg HLS pipeline, and static viewer files.
- `edge-server/` contains an Nginx reverse proxy with disk caching and cache status response headers, plus Docker Compose configuration.
- `viewer-frontend/` contains a catalogue, HLS player, and playback telemetry scripts.
- `ai-monitoring-server/` contains telemetry ingestion, buffering labels/features, baseline/model inference, a dashboard, and a training pipeline.
- `experiments/` contains LAN data collection guidance, an edge cache script, network impairment guidance, and AI evaluation artifacts.
- Existing `origin-server/processed/` has HLS playlists and segments for one video ID. This proves artifacts exist, but does not prove the current source can reproduce them.
- `PROJECT_STATUS.md` did not exist before this assessment. No `docs/` directory or root `.env.example` is present.

### Environment and constraints

- Workspace host is Windows PowerShell. Python 3.11.9 is available through the two checked-in service virtual environments; Python is not on the system PATH.
- Both virtual environments include the expected service dependencies (FastAPI, scikit-learn, pandas, and NumPy were confirmed in the AI environment).
- FFmpeg/ffprobe, Nginx, Docker, Node.js, and Git are not available on PATH in this workspace. FFmpeg and Nginx operations cannot be executed here until installed or run on their target machines.
- The repository contains a `.git` directory, but Git CLI is unavailable, so working-tree status could not be inspected.
- Two device IPs are available to the user; their values and role mapping have not yet been provided. The third machine address remains unknown.

### Architecture

```text
Admin browser ──upload──> Machine A: FastAPI + SQLite + FFmpeg + HLS files
Viewer browser ─────────> Machine B: Nginx reverse proxy + disk cache ──> Machine A
Viewer browser ──telemetry (best effort)──> Machine C: FastAPI + SQLite + prediction/dashboard
```

The viewer should use Machine B for video delivery. Machine C remains outside the playback path; telemetry failures must not stop playback.

### Network and deployment risks

- Network addresses are inconsistent: the README and edge README use sample `192.168.1.x` addresses, while origin config, Nginx, and viewer JavaScript hard-code `10.1.x` addresses. The origin config reads only edge and AI IP variables; browser and Nginx URLs remain hard-coded.
- Current origin CORS allows every origin. The upload route has no authentication or network allowlist, despite the project security requirements.
- The README describes a three-laptop deployment, but only two IPs are currently known. A third laptop is still required for the full target architecture; development/testing can proceed with Machine C offline.
- This Windows workspace cannot validate Nginx configuration or actual FFmpeg encoding until those tools are installed or checked on the target laptops.

### Required dependencies

- Machine A: Python 3.11+, packages in `origin-server/requirements.txt`, FFmpeg and ffprobe.
- Machine B: Nginx 1.24+ (native Linux/macOS or Docker Desktop on Windows); Docker Compose is the documented Windows path.
- Machine C: Python 3.11+, packages in `ai-monitoring-server/requirements.txt`.
- Viewer: browser with HLS.js support; no Node build step is required.

### Current repository structure

```text
origin-server/          FastAPI upload, SQLite, FFmpeg processing, static pages
edge-server/            Nginx config and Docker Compose
ai-monitoring-server/   Telemetry API, prediction, dashboard, training scripts
viewer-frontend/        Static catalogue and playback UI
experiments/            Data collection, cache and AI evaluation material
README.md               Existing quick start and project summary
PROJECT_STATUS.md       Milestone decisions, findings, tests, and remaining work
```

### Milestone 1 plan

1. Audit the existing upload, metadata, FFmpeg, HLS serving, catalogue, and player paths; preserve working files and artifacts.
2. Fix concrete defects found in the existing implementation rather than generating a replacement application.
3. Centralize LAN configuration so the supplied device IPs can be entered once without editing application logic in multiple places.
4. Verify origin API behavior, HLS output validation, viewer URLs, and upload validation with available tools. Record any checks blocked by missing FFmpeg/Nginx.
5. Acceptance criteria: upload an MP4 through the admin UI/API, process it into validated 360p/480p/720p HLS renditions, list it in the viewer, and play it from a browser.

### Tests and results

- `origin-server/.venv/Scripts/python.exe -m unittest discover -s tests -v` — passed (3 tests). Simulated FFmpeg output verifies successful staged publication, missing-segment rejection/cleanup, and invalid-video rejection before transcoding.
- `ai-monitoring-server/.venv/Scripts/python.exe -m unittest discover -s tests -v` — passed (4 tests). Coverage includes timezone-aware telemetry timestamps, UTC persistence, 10-second event labeling, and prior-sample buffer trend calculation.
- Origin FastAPI app import/OpenAPI inspection — passed; upload, video metadata, HLS, and health routes are registered.
- Existing HLS playlists for one video — all four playlists reference files that exist. This validates the checked-in output only, not a fresh FFmpeg run.
- FFmpeg, ffprobe, Nginx, Docker, and Git command checks — unavailable on PATH in this workspace.
- Full Milestone 1 acceptance cannot be confirmed in this workspace until FFmpeg is available and the required browser/server flow can run.

### Milestone 1 changes so far

- FFmpeg output is written to a per-job staging directory. Playlists must be complete and every referenced non-empty segment must exist before a master playlist is published.
- ffprobe must report a valid duration and at least one video stream before encoding starts.
- FFmpeg failures, timeouts, and output validation failures mark the job/video failed and remove temporary output.
- `FFPROBE_BIN` is now independently configurable instead of deriving its name by replacing a substring in `FFMPEG_BIN`.

### Remaining work

- Obtain the two IP values and map each to Origin, Edge, or AI/Monitoring; obtain/configure the third machine when available.
- Replace conflicting hard-coded and sample IP values with centralized configuration and deployment examples.
- Complete the upload validation and central network configuration; run real FFmpeg/browser smoke checks when tools and target-machine access are available.
- Then separately verify distributed deployment, edge cache behavior, telemetry collection, and model evaluation on real sessions.
