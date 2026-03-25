from __future__ import annotations

from typing import Any, Optional
import json

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
from pathlib import Path
import subprocess
import os
import re
import shutil
from .ai.llm_client import LLMClient

from .config import settings
from .models import normalize_event_kind
from .router import WebhookRouter
from .handlers.mr_handler import MRHandler
from .handlers.push_handler import PushHandler
from .state.store import SQLiteIdempotencyStore

app = FastAPI(title="GitFlow Guardian")

router = WebhookRouter(push_handler=PushHandler(), mr_handler=MRHandler())
idempotency_store = SQLiteIdempotencyStore(database_url=settings.database_url)


@app.on_event("startup")
async def _startup() -> None:
    await idempotency_store.init()


@app.post("/webhook")
async def gitlab_webhook(
    request: Request,
    x_gitlab_event: str | None = Header(default=None, alias="X-Gitlab-Event"),
    x_gitlab_delivery: str | None = Header(default=None, alias="X-Gitlab-Delivery"),
    x_gitlab_event_uuid: str | None = Header(default=None, alias="X-Gitlab-Event-UUID"),
):
    try:
        body = await request.json()
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="Invalid JSON payload")

    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Invalid JSON payload (expected object)")

    # Validate secret token (GitLab sends it in X-Gitlab-Token)
    x_gitlab_token = request.headers.get("X-Gitlab-Token") or request.headers.get("X-Gitlab-Token".lower())
    if not x_gitlab_token or x_gitlab_token != settings.gitlab_webhook_secret:
        raise HTTPException(status_code=401, detail="Invalid GitLab webhook token")

    headers = {k: v for k, v in request.headers.items()}

    # Idempotency key: prefer GitLab's UUIDs; fall back to a best-effort key.
    event_id = (
        x_gitlab_event_uuid
        or x_gitlab_delivery
        or f"{body.get('object_kind')}:{body.get('ref')}:{body.get('after') or body.get('before')}"
    )

    res = await idempotency_store.check_and_mark(event_id=event_id)
    if res.already_processed:
        return {"ok": True, "duplicate": True, "event_id": res.event_id}

    try:
        outcome_result = await router.route(headers=headers, payload=body)
        event_kind = outcome_result.get("kind") or normalize_event_kind(headers, body) or "unknown"
        await idempotency_store.record_event_log(
            event_id=event_id,
            event_kind=str(event_kind),
            summary=outcome_result.get("outcome") or {},
        )
    except Exception:
        # Note: we intentionally do not remove the idempotency record to avoid retry storms.
        # In production, you might add a "failed" state and enable controlled retries.
        raise
    return {"ok": True}


@app.get("/dashboard")
async def dashboard() -> HTMLResponse:
    html = """
<!doctype html>
<html>
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>GitFlow Guardian - Dashboard</title>
  <style>
    body { font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Arial, sans-serif; margin: 24px; }
    table { border-collapse: collapse; width: 100%; margin-top: 12px; }
    th, td { border: 1px solid #ddd; padding: 8px; vertical-align: top; }
    th { background: #f6f6f6; }
    pre { white-space: pre-wrap; word-break: break-word; margin: 0; }
    .muted { color: #666; font-size: 12px; }
    .top { display: flex; justify-content: space-between; align-items: baseline; gap: 16px; }
    button { padding: 8px 12px; cursor: pointer; }
  </style>
</head>
<body>
  <div class="top">
    <div>
      <h2>GitFlow Guardian - Dashboard</h2>
      <div class="muted">Last processed webhook events (push + merge requests)</div>
    </div>
    <div>
      <button onclick="loadData()">Refresh</button>
    </div>
  </div>

  <div id="status" class="muted">Loading...</div>
  <table id="tbl" style="display:none">
    <thead>
      <tr>
        <th>Time (UTC)</th>
        <th>Kind</th>
        <th>Event ID</th>
        <th>Outcome</th>
      </tr>
    </thead>
    <tbody></tbody>
  </table>

  <script>
    async function loadData() {
      const res = await fetch('/dashboard/data');
      const data = await res.json();
      const status = document.getElementById('status');
      const tbl = document.getElementById('tbl');
      const tbody = tbl.querySelector('tbody');
      tbody.innerHTML = '';
      if (!data.items || data.items.length === 0) {
        status.textContent = 'No processed events yet.';
        tbl.style.display = 'none';
        return;
      }
      status.textContent = '';
      tbl.style.display = 'table';
      for (const item of data.items) {
        const tr = document.createElement('tr');
        const tdTime = document.createElement('td');
        const tdKind = document.createElement('td');
        const tdId = document.createElement('td');
        const tdOutcome = document.createElement('td');
        tdTime.textContent = item.processed_at || '';
        tdKind.textContent = item.event_kind || '';
        tdId.textContent = item.event_id || '';
        const pre = document.createElement('pre');
        pre.textContent = JSON.stringify(item.summary || {}, null, 2);
        tdOutcome.appendChild(pre);
        tr.appendChild(tdTime);
        tr.appendChild(tdKind);
        tr.appendChild(tdId);
        tr.appendChild(tdOutcome);
        tbody.appendChild(tr);
      }
    }
    loadData();
  </script>
</body>
</html>
"""
    return HTMLResponse(html)


@app.get("/dashboard/data")
async def dashboard_data() -> dict[str, Any]:
    items = await idempotency_store.list_recent_event_logs(limit=25)
    return {"items": items}


# -----------------------------
# Web UI (HTML chat-like) API
# -----------------------------

class ChatMessage(BaseModel):
    message: str


_ui_session: dict[str, Any] = {
    "local_path": None,
    "remote_url": None,
    "history": [],
    "last_analysis": None,
    # Interactive push flow state (driven by the HTML UI at `/`).
    "push_flow": {
        "state": None,  # None | "awaiting_branch" | "awaiting_commit"
        "target_branch": None,
        "commit_message": None,
    },
}

def _get_git_executable() -> str:
    """
    Resolve git executable for the running process.
    Note: the PATH may differ between your terminal and the uvicorn process.
    If set, `GIT_EXECUTABLE` should be an absolute path to git.exe.
    """
    # Prefer value loaded from `.env` via pydantic-settings.
    if getattr(settings, "git_executable", ""):
        return settings.git_executable.strip()
    found = shutil.which("git")
    return found or "git"


def _run_cmd(cmd: list[str], *, cwd: str, timeout_s: int = 60) -> tuple[int, str]:
    """Run a subprocess command and return (returncode, combined output)."""
    try:
        proc = subprocess.run(
            cmd,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        out = (proc.stdout or "") + (proc.stderr or "")
        return proc.returncode, out.strip()
    except FileNotFoundError as e:
        # Common when the executable is not in PATH for the running process.
        return 127, f"Command not found: {cmd[0]}. ({e})"


def _extract_path_from_text(text: str) -> Optional[str]:
    # Matches Windows absolute paths like C:\Users\...\project
    m = re.search(r"[A-Za-z]:\\[^\s]+", text)
    return m.group(0) if m else None


def _extract_git_url_from_text(text: str) -> Optional[str]:
    m = re.search(r"https?://\S+\.git", text)
    return m.group(0) if m else None


def _ui_git(path: str, args: list[str], *, timeout_s: int = 30) -> dict[str, Any]:
    """
    Run a git command for the UI and return structured output.
    We keep it best-effort: failures are returned as messages (no exceptions).
    """
    git_cmd = _get_git_executable()
    code, out = _run_cmd([git_cmd, *args], cwd=path, timeout_s=timeout_s)
    return {"ok": code == 0, "returncode": code, "output": out}


def _format_git_result(title: str, res: dict[str, Any]) -> str:
    """
    Format git outputs in a way that the HTML UI renders nicely.
    """
    out = res.get("output") or ""
    codeblock = f"```text\n{out}\n```" if out else "```text\n(no output)\n```"
    status = "✓" if res.get("ok") else "✗"
    return f"{status} {title}\n{codeblock}"


def _extract_origin_branch_from_text(text: str) -> Optional[str]:
    m = re.search(r"origin/([A-Za-z0-9._/-]+)", text)
    return m.group(1) if m else None


def _extract_n_from_text(text: str, default_n: int = 10) -> int:
    m = re.search(r"\b(\d{1,3})\b", text)
    if not m:
        return default_n
    try:
        n = int(m.group(1))
        return max(1, min(n, 50))
    except Exception:
        return default_n


def _extract_branch_for_remote_log(text: str) -> Optional[str]:
    """
    Extract branch name for remote log-like requests.
    Accepts:
    - `origin/<branch>`
    - `sur <branch>` / `vers <branch>` (heuristic)
    """
    b = _extract_origin_branch_from_text(text)
    if b:
        return b
    m = re.search(r"\b(?:sur|vers)\s+([A-Za-z0-9._-]{3,120})\b", text, flags=re.IGNORECASE)
    if m:
        return m.group(1)
    return None


def analyze_project(path: str) -> dict[str, Any]:
    """
    Lightweight local analyzer used by the HTML UI:
    - checks .gitignore for env/venv/__pycache__
    - scans python files for debug prints (best effort)
    - runs `git status` if git exists
    """
    p = Path(path)
    if not p.exists() or not p.is_dir():
        return {"error": f"Path not found: {path}"}

    issues: list[dict[str, Any]] = []
    gitignore_path = p / ".gitignore"

    has_gitignore = gitignore_path.exists()
    content = gitignore_path.read_text(encoding="utf-8", errors="ignore") if has_gitignore else ""

    required_patterns = [
        ("env_files", ".env", "Missing ignore for `.env` (secrets risk).", "high"),
        ("venv", ".venv/", "Missing ignore for `.venv/` virtual environment.", "high"),
        ("venv2", "venv/", "Missing ignore for `venv/` virtual environment.", "medium"),
        ("pycache", "__pycache__/", "Missing ignore for `__pycache__/`.", "medium"),
        ("secrets_1", "*.pem", "Missing ignore for `*.pem` secrets/certs.", "high"),
        ("secrets_2", "credentials*.json", "Missing ignore for `credentials*.json` secrets.", "high"),
        ("secrets_3", "service-account*.json", "Missing ignore for `service-account*.json` secrets.", "high"),
        ("secrets_4", "secrets*.json", "Missing ignore for `secrets*.json` secrets.", "high"),
        ("pytest_cache", ".pytest_cache/", "Missing ignore for `.pytest_cache/`.", "low"),
        ("ruff_cache", ".ruff_cache/", "Missing ignore for `.ruff_cache/`.", "low"),
        ("data_sqlite", "data/", "Missing ignore for `data/` runtime folder.", "medium"),
    ]
    for _, pat, msg, sev in required_patterns:
        if pat not in content:
            issues.append({"type": "gitignore_missing", "severity": sev, "msg": msg})

    # If .env exists, mention it (even if ignored, it exists locally)
    env_file = p / ".env"
    if env_file.exists():
        issues.append({"type": "env_exists", "severity": "info", "msg": ".env exists locally (make sure it is ignored)."})

    # Scan debug prints (limit to first 200 .py files for speed)
    py_files: list[Path] = []
    for f in p.rglob("*.py"):
        if any(part in {".git", "__pycache__", "node_modules", ".venv", "venv"} for part in f.parts):
            continue
        py_files.append(f)
        if len(py_files) >= 200:
            break

    debug_hits: list[str] = []
    for f in py_files:
        try:
            lines = f.read_text(encoding="utf-8", errors="ignore").splitlines()
            for i, line in enumerate(lines, 1):
                # Heuristic: print(...) not commented
                if "print(" in line and not line.strip().startswith("#"):
                    debug_hits.append(f"{f.relative_to(p)}:{i}")
                    if len(debug_hits) >= 10:
                        break
            if len(debug_hits) >= 10:
                break
        except Exception:
            continue

    if debug_hits:
        issues.append({"type": "debug_prints", "severity": "low", "msg": f"print() found: {', '.join(debug_hits)}"})

    # git status
    git_status = "git not available"
    try:
        git_cmd = _get_git_executable()
        code, out = _run_cmd([git_cmd, "status", "--short"], cwd=str(p))
        if code == 0:
            git_status = out or "clean"
        else:
            git_status = out or "git status failed"
    except Exception:
        git_status = "git not installed"

    return {
        "path": str(p),
        "has_gitignore": has_gitignore,
        "issues_count": len(issues),
        "issues": issues,
        "git_status": git_status,
    }


def fix_gitignore(path: str) -> dict[str, Any]:
    """Create or update `.gitignore` with safe defaults for Python projects."""
    p = Path(path)
    if not p.exists() or not p.is_dir():
        return {"success": False, "msg": f"Path not found: {path}"}

    block = """# GitFlow Guardian (Python)
__pycache__/
*.py[cod]
*.pyo
*.pyd
*.egg-info/
dist/
build/

# Environment / secrets
.env
.env.*
!.env.example
.venv/
venv/

# Caches / test tooling
.pytest_cache/
.ruff_cache/
.mypy_cache/
.coverage
coverage.xml

# Secrets material (common patterns)
*.pem
*.key
*.crt
*.p12
*.pfx
credentials*.json
service-account*.json
secrets*.json

# IDE
.vscode/
.idea/

# Runtime data
data/
*.sqlite3
*.log

# OS
Thumbs.db
.DS_Store
"""
    gitignore_path = p / ".gitignore"
    if gitignore_path.exists():
        existing = gitignore_path.read_text(encoding="utf-8", errors="ignore")
        key_checks = [".venv/", ".pytest_cache/", "secrets*.json", "data/"]
        if any(k not in existing for k in key_checks):
            gitignore_path.write_text(existing.rstrip() + "\n\n" + block, encoding="utf-8")
    else:
        gitignore_path.write_text(block, encoding="utf-8")

    return {"success": True, "msg": "Ajout/creation de .gitignore: venv + secrets/API + caches + data.", "path": str(gitignore_path)}


def git_push(path: str, remote: str, *, branch: str, message: str) -> dict[str, Any]:
    """
    Push local folder to GitLab remote via git.
    Requires git installed and credentials available in the provided remote URL.
    """
    p = Path(path)
    if not p.exists() or not p.is_dir():
        return {"success": False, "msg": f"Path not found: {path}"}

    git_cmd = _get_git_executable()
    # Validate `git` is available for the process running the server.
    git_check_code, git_check_out = _run_cmd([git_cmd, "--version"], cwd=str(p), timeout_s=10)
    if git_check_code == 127:
        return {
            "success": False,
            "msg": "git introuvable pour le serveur. Installe Git ou définis `GIT_EXECUTABLE` (chemin git.exe) avant de lancer uvicorn.",
            "git_error": git_check_out,
            "results": [],
        }

    git_dir = p / ".git"
    results: list[str] = []

    # Before pushing: ensure .gitignore is safe (venv + secrets + caches + runtime data).
    try:
        analysis = analyze_project(str(p))
        issues = analysis.get("issues") or []
        if issues:
            # Warn, but do not block the user: agent must remain demo-friendly.
            top = issues[:6]
            short = "; ".join(str(i.get("msg", "")).strip() for i in top if i.get("msg"))
            results.append(f"push warnings: {len(issues)} issue(s) found (top): {short}")
        # If .gitignore is missing critical rules, fix it automatically.
        gitignore_missing = not analysis.get("has_gitignore", False)
        if gitignore_missing:
            ig = fix_gitignore(str(p))
            results.append(f"auto: fix_gitignore: {ig.get('msg')}")
        else:
            # If key lines are still missing, append them.
            content = (p / ".gitignore").read_text(encoding="utf-8", errors="ignore")
            key_checks = [".venv/", "secrets*.json", ".pytest_cache/", "data/"]
            if any(k not in content for k in key_checks):
                ig = fix_gitignore(str(p))
                results.append(f"auto: fix_gitignore: {ig.get('msg')}")
    except Exception as e:
        results.append(f"auto: gitignore fix skipped ({str(e)[:120]})")

    # Init git if needed
    if not git_dir.exists():
        code, out = _run_cmd([git_cmd, "init"], cwd=str(p))
        results.append(f"git init: {'ok' if code == 0 else 'fail'} {out[:160]}")

    # Ensure user identity for commit
    _run_cmd([git_cmd, "config", "user.name", "gitflow-guardian"], cwd=str(p))
    _run_cmd([git_cmd, "config", "user.email", "gitflow-guardian@example.com"], cwd=str(p))

    # Set remote
    _run_cmd([git_cmd, "remote", "remove", "origin"], cwd=str(p))
    code, out = _run_cmd([git_cmd, "remote", "add", "origin", remote], cwd=str(p))
    results.append(f"git remote add: {'ok' if code == 0 else 'fail'} {out[:160]}")

    # Pull/rebase remote changes before commit+push (best-effort).
    # We must not auto-resolve merge conflicts. If conflicts appear, we return failure.
    stashed = False
    try:
        code, dirty = _run_cmd([git_cmd, "status", "--porcelain"], cwd=str(p), timeout_s=10)
        is_dirty = bool((dirty or "").strip())
        if is_dirty:
            code2, out2 = _run_cmd(
                [git_cmd, "stash", "push", "-u", "-m", "gitflow_guardian_pre_push"],
                cwd=str(p),
                timeout_s=10,
            )
            stashed = code2 == 0
            results.append(f"git stash: {'ok' if stashed else 'skip'} {out2[:120]}")
    except Exception as e:
        results.append(f"pre-pull stash skipped ({str(e)[:100]})")

    # Only attempt pull if the remote branch exists.
    try:
        code_f, out_f = _run_cmd([git_cmd, "fetch", "origin", branch], cwd=str(p), timeout_s=20)
        if code_f == 0:
            code_r, out_r = _run_cmd([git_cmd, "pull", "--rebase", "origin", branch], cwd=str(p), timeout_s=60)
            results.append(f"git pull --rebase: {'ok' if code_r == 0 else 'fail'} {out_r[:160]}")
        else:
            results.append(f"remote branch not found (fetch): {out_f[:120]}")
    except Exception as e:
        results.append(f"pre-pull failed ({str(e)[:100]})")

    if stashed:
        try:
            code_p, out_p = _run_cmd([git_cmd, "stash", "pop"], cwd=str(p), timeout_s=20)
            results.append(f"git stash pop: {'ok' if code_p == 0 else 'fail'} {out_p[:160]}")
        except Exception as e:
            results.append(f"stash pop failed ({str(e)[:100]})")

    # If there are unresolved conflicts, do not proceed with commit/push.
    try:
        code_u, out_u = _run_cmd([git_cmd, "diff", "--name-only", "--diff-filter=U"], cwd=str(p), timeout_s=10)
        if code_u == 0 and (out_u or "").strip():
            return {
                "success": False,
                "results": results,
                "msg": "Conflits détectés après pull/rebase. Résous manuellement puis réessaie.",
            }
    except Exception:
        # If detection fails, continue best-effort.
        pass

    # Stage
    code, out = _run_cmd([git_cmd, "add", "-A"], cwd=str(p))
    results.append(f"git add: {'ok' if code == 0 else 'fail'} {out[:160]}")

    # Commit
    code, out = _run_cmd([git_cmd, "commit", "-m", message], cwd=str(p))
    if "nothing to commit" in out.lower():
        results.append("Rien à commiter — déjà à jour")
    else:
        results.append(f"git commit: {'ok' if code == 0 else 'fail'} {out[:160]}")

    # Push to the requested branch.
    code, out = _run_cmd([git_cmd, "push", "-u", "origin", f"HEAD:{branch}"], cwd=str(p))
    results.append(f"git push {branch}: {'ok' if code == 0 else 'fail'} {out[:160]}")

    if code == 0:
        return {"success": True, "results": results, "msg": f"Push réussi vers {branch}."}

    return {"success": False, "results": results, "msg": f"Push failed for branch: {branch}."}


def _extract_branch_from_text(text: str) -> Optional[str]:
    """
    Extract a branch candidate from user text.

    Supports common patterns:
    - "push to feature/demo"
    - "branch: bugfix/xyz"
    - raw "feature/..." or "bugfix/..." tokens
    """
    # Prefer explicit "to/vers/sur branch"
    m = re.search(r"(?:to|vers|sur)\s+([A-Za-z0-9._/-]+)", text, flags=re.IGNORECASE)
    if m:
        return m.group(1)

    # Or direct token patterns.
    m2 = re.search(
        r"\b(feature/[A-Za-z0-9._/-]+|bugfix/[A-Za-z0-9._/-]+|hotfix/[A-Za-z0-9._/-]+|main|master)\b",
        text,
    )
    if m2:
        return m2.group(1)

    # Fallback: accept a simple branch name token like `demo-branch`.
    # This is useful for the UI flow where the user explicitly chooses the branch.
    # We intentionally keep this conservative: no spaces; allow [A-Za-z0-9._/-] but disallow obvious commands.
    if any(cmd in text.lower() for cmd in ["push", "pusher", "envoie", "envoi", "commit", "gen"]):
        return None
    m3 = re.fullmatch(r"[A-Za-z0-9._-]{3,120}", text.strip())
    if m3:
        return text.strip()

    return None


def _extract_commit_message_from_text(text: str) -> Optional[str]:
    """
    Extract a commit message when the user provides it as:
    - "commit: <message>"
    """
    m = re.search(r"commit\s*:\s*(.+)$", text, flags=re.IGNORECASE | re.DOTALL)
    if m:
        msg = m.group(1).strip()
        return msg or None
    return None


async def _generate_commit_message_via_llm(*, path: str) -> str:
    """
    Generate a conventional commit message using LLM.
    Best-effort: if LLM is unavailable, returns a deterministic fallback.
    """
    groq_key = os.getenv("GROQ_API_KEY") or getattr(settings, "llm_api_key", "") or ""
    if not groq_key:
        return "chore: improve project hygiene"

    git_cmd = _get_git_executable()
    # Keep prompt small: just grab a short status snapshot.
    try:
        code, out = _run_cmd([git_cmd, "status", "--porcelain"], cwd=path, timeout_s=10)
        status_snapshot = out if code == 0 else ""
    except Exception:
        status_snapshot = ""

    llm = LLMClient(api_key=groq_key, base_url=settings.llm_base_url, model=settings.llm_model)
    messages: list[dict[str, Any]] = [
        {
            "role": "system",
            "content": (
                "You create a single conventional commit message for an automated push.\n"
                "Return STRICT JSON only in the format: {\"suggested_message\": \"...\"}\n"
                "Message must be <= 72 characters and should reflect typical gitflow fixes."
            ),
        },
        {
            "role": "user",
            "content": (
                f"Generate a commit message for the following git status:\n{status_snapshot}\n\n"
                "If the status suggests hygiene fixes (gitignore/venv removals), prefer 'chore:' or 'fix:' accordingly."
            ),
        },
    ]

    raw = await llm.chat_completion(messages=messages, response_format=None)
    try:
        parsed = llm.parse_json_strict(raw)
        msg = str(parsed.get("suggested_message") or "").strip()
        return msg[:72] if msg else "chore: improve project hygiene"
    except Exception:
        return "chore: improve project hygiene"


@app.get("/")
async def root_ui() -> HTMLResponse:
    """
    Serves the chat UI (index.html).
    By default we try to load it from your Downloads example:
    - c:\\Users\\Mega-PC\\Downloads\\files\\index.html
    You can override with env var `UI_INDEX_PATH`.
    """
    ui_path = os.getenv("UI_INDEX_PATH", r"c:\Users\Mega-PC\Downloads\files\index.html")
    p = Path(ui_path)
    if not p.exists():
        # Fallback: show the Dashboard if the UI file is missing.
        return HTMLResponse(
            "<html><body><h3>UI not found</h3><p>Set UI_INDEX_PATH to your index.html location.</p></body></html>",
            status_code=200,
        )
    return HTMLResponse(p.read_text(encoding="utf-8", errors="ignore"))


@app.get("/health")
async def health() -> dict[str, Any]:
    """Health check used by the HTML UI."""
    return {"status": "ok", "groq": bool(os.getenv("GROQ_API_KEY") or getattr(settings, "llm_api_key", ""))}


@app.get("/session")
async def get_session() -> dict[str, Any]:
    return {
        "local_path": _ui_session.get("local_path"),
        "remote_url": _ui_session.get("remote_url"),
        "last_analysis": _ui_session.get("last_analysis"),
        "history_len": len(_ui_session.get("history") or []),
        "issues_count": len((_ui_session.get("last_analysis") or {}).get("issues") or []),
    }


@app.post("/reset")
async def reset_session() -> dict[str, Any]:
    _ui_session.update({"local_path": None, "remote_url": None, "history": [], "last_analysis": None})
    return {"ok": True}


@app.post("/chat")
async def chat(msg: ChatMessage) -> dict[str, Any]:
    try:
        text = (msg.message or "").strip()
        if not text:
            return {"response": "Empty message.", "tool_executed": None, "session": await get_session()}

        # Always try to extract path/remote locally (fast + reliable).
        maybe_path = _extract_path_from_text(text)
        session = await get_session()
        if maybe_path:
            _ui_session["local_path"] = maybe_path
            return {
                "response": f"📁 Chemin enregistré: {maybe_path}",
                "tool_executed": None,
                "session": await get_session(),
            }

        maybe_remote = _extract_git_url_from_text(text)
        if maybe_remote:
            _ui_session["remote_url"] = maybe_remote
            return {
                "response": f"🔗 Remote Git enregistré: {maybe_remote}",
                "tool_executed": None,
                "session": await get_session(),
            }

        # Git inspection commands for the UI (no mutations).
        # We detect them early so they don't accidentally trigger the push workflow.
        t = text.lower()
        path = _ui_session.get("local_path")
        if (
            # status-like
            ("git status" in t or "show git status" in t or "status" in t or "statut" in t or "etat" in t)
            or ("git remote" in t or "remote -v" in t or "url remote" in t or "adresse remote" in t or "origin" in t and "url" in t)
            or ("git branch -r" in t or "remote branches" in t or "branches distantes" in t)
            or (("git branch" in t or "branches" in t) and "remote" in t and path)
            or ("git fetch" in t or "rafraichir" in t or "rafraîchir" in t or "mettre a jour remote" in t or "sync remote" in t)
            or ("remote" in t and ("log" in t or "commits" in t or "pushes" in t or "derniers" in t or "historique" in t or "pousses" in t) and path)
            or (("derniers commits" in t or "historique remote" in t or "dernier push" in t or "derniers push" in t) and path)
            # plain "branches" (local)
            or ("branches" in t and "remote" not in t and path)
        ):
            if not path:
                return {"response": "❌ Donne-moi d'abord le chemin du dossier.", "tool_executed": None, "session": await get_session()}

            # Specific commands
            if "git status" in t or "show git status" in t or ("statut" in t) or ("etat" in t) or ("situation" in t) or ("status" in t and "git" in t):
                res = _ui_git(path, ["status", "-sb"], timeout_s=20)
                return {"response": _format_git_result("git status -sb", res), "tool_executed": None, "session": await get_session()}

            if "git remote" in t or "remote -v" in t or "url remote" in t or "adresse remote" in t or ("origin" in t and ("url" in t or "adresse" in t)):
                res = _ui_git(path, ["remote", "-v"], timeout_s=20)
                return {"response": _format_git_result("git remote -v", res), "tool_executed": None, "session": await get_session()}

            if "git branch -r" in t or "remote branches" in t or "branches distantes" in t or ("branches" in t and "distant" in t):
                res = _ui_git(path, ["branch", "-r", "--list"], timeout_s=20)
                return {"response": _format_git_result("git branch -r", res), "tool_executed": None, "session": await get_session()}

            if "git fetch" in t or "rafraichir" in t or "rafraîchir" in t or "mettre a jour remote" in t or "sync remote" in t:
                res = _ui_git(path, ["fetch", "--prune", "origin"], timeout_s=60)
                return {"response": _format_git_result("git fetch --prune origin", res), "tool_executed": None, "session": await get_session()}

            # Remote commits / last pushes
            if "remote" in t and ("log" in t or "commits" in t or "pushes" in t):
                n = _extract_n_from_text(text, default_n=10)
                branch = _extract_branch_for_remote_log(text)
                if not branch:
                    # Fallback: current branch -> origin/<current>
                    cur = _ui_git(path, ["rev-parse", "--abbrev-ref", "HEAD"], timeout_s=10)
                    branch = (cur.get("output") or "").strip() or None
                if not branch:
                    return {"response": "Je ne sais pas quelle branche regarder côté remote. Écris `origin/nom-de-branche`.", "tool_executed": None, "session": await get_session()}

                # Make sure remote refs are current
                _ui_git(path, ["fetch", "--prune", "origin"], timeout_s=60)
                res = _ui_git(
                    path,
                    ["log", f"origin/{branch}", "-n", str(n), "--oneline", "--decorate"],
                    timeout_s=30,
                )
                return {
                    "response": _format_git_result(f"remote log origin/{branch} (last {n})", res),
                    "tool_executed": None,
                    "session": await get_session(),
                }

            if "git branch" in t and "remote" in t and path:
                res = _ui_git(path, ["branch", "-a", "--list"], timeout_s=20)
                return {"response": _format_git_result("git branch -a", res), "tool_executed": None, "session": await get_session()}

            # Local branches list (when user asks generally).
            if "branches" in t and "remote" not in t and path:
                res = _ui_git(path, ["branch", "--list", "--format", "%(refname:short)"], timeout_s=20)
                return {"response": _format_git_result("git branch (local)", res), "tool_executed": None, "session": await get_session()}

            if "derniers commits" in t and path and "remote" not in t:
                n = _extract_n_from_text(text, default_n=10)
                res = _ui_git(path, ["log", "-n", str(n), "--oneline", "--decorate"], timeout_s=30)
                return {"response": _format_git_result(f"local log (last {n})", res), "tool_executed": None, "session": await get_session()}

        # Consume messages for the interactive push workflow (branch + commit message).
        push_flow = _ui_session.get("push_flow") or {}
        push_state = push_flow.get("state")
        if push_state in {"awaiting_branch", "awaiting_commit"}:
            path = _ui_session.get("local_path")
            remote = _ui_session.get("remote_url")
            if not path or not remote:
                _ui_session["push_flow"] = {"state": None, "target_branch": None, "commit_message": None}
                return {"response": "❌ Session push invalide. Donne-moi le chemin et l'URL remote, puis réessaie.", "tool_executed": None, "session": await get_session()}

            if push_state == "awaiting_branch":
                branch = _extract_branch_from_text(text)
                if not branch:
                    return {
                        "response": "Étape 1/3: sur quelle branche tu veux pousser ? (ex: `demo-branch` ou `main`)\nRépond juste par le nom.",
                        "tool_executed": None,
                        "session": await get_session(),
                    }
                _ui_session["push_flow"]["target_branch"] = branch
                _ui_session["push_flow"]["state"] = "awaiting_commit"
                return {
                    "response": f"Étape 2/3: branche enregistrée = `{branch}`.\nMessage de commit :\n- soit `commit: ton message`\n- soit `gen` (bot génère un message)",
                    "tool_executed": None,
                    "session": await get_session(),
                }

            # awaiting_commit
            commit_message = _extract_commit_message_from_text(text)
            t = text.strip().lower()
            if t in {"gen", "generate", "auto", "génère", "génere"}:
                commit_message = await _generate_commit_message_via_llm(path=path)
            elif not commit_message:
                commit_message = text[:240]

            if not commit_message:
                return {"response": "Étape 2/3: je n'ai pas compris le commit.\nRéponds `commit: ...` ou `gen`.", "tool_executed": None, "session": await get_session()}

            target_branch = _ui_session["push_flow"].get("target_branch")
            if not target_branch:
                _ui_session["push_flow"] = {"state": None, "target_branch": None, "commit_message": None}
                return {"response": "Erreur push_flow: branche manquante. Fais `push` et recommence.", "tool_executed": None, "session": await get_session()}

            result = git_push(path, remote, branch=str(target_branch), message=str(commit_message))
            tool_executed = {"name": "git_push", "result": json.dumps(result, ensure_ascii=False)}
            _ui_session["push_flow"] = {"state": None, "target_branch": None, "commit_message": None}
            return {"response": result.get("msg") or ("Push OK" if result.get("success") else "Push failed"), "tool_executed": tool_executed, "session": await get_session()}

        groq_key = os.getenv("GROQ_API_KEY") or getattr(settings, "llm_api_key", "") or ""
        if not groq_key:
            # Fallback: deterministic behavior if LLM is not configured.
            t = text.lower()
            if any(x in t for x in ["analyze", "analyse", "scan", "check", "analyser"]):
                path = _ui_session.get("local_path")
                if not path:
                    return {"response": "❌ Donne-moi d'abord le chemin du dossier (ex: C:\\Users\\...\\mon-projet).", "tool_executed": None, "session": session}
                result = analyze_project(path)
                _ui_session["last_analysis"] = result
                tool_executed = {"name": "analyze_project", "result": json.dumps(result, ensure_ascii=False)}
                return {"response": "✅ Analyse terminée.", "tool_executed": tool_executed, "session": await get_session()}

            if ("fix" in t and "gitignore" in t) or ("gitignore" in t and "fix" in t) or t.strip() == "fix gitignore":
                path = _ui_session.get("local_path")
                if not path:
                    return {"response": "❌ Donne-moi d'abord le chemin du dossier.", "tool_executed": None, "session": session}
                result = fix_gitignore(path)
                tool_executed = {"name": "fix_gitignore", "result": json.dumps(result, ensure_ascii=False)}
                return {"response": f"✅ .gitignore appliqué.\n{result.get('msg','')}", "tool_executed": tool_executed, "session": await get_session()}

            if "push" in t or "pusher" in t or "envoie" in t or "envoi" in t:
                path = _ui_session.get("local_path")
                remote = _ui_session.get("remote_url")
                if not path or not remote:
                    return {"response": "❌ J'ai besoin du chemin local et du remote Git (URL .git).", "tool_executed": None, "session": session}
                _ui_session["push_flow"]["state"] = "awaiting_branch"
                _ui_session["push_flow"]["target_branch"] = None
                _ui_session["push_flow"]["commit_message"] = None
                return {"response": "Étape 1/3: sur quelle branche tu veux pousser ? (ex: `demo-branch` ou `main`)\nRépond juste par le nom.", "tool_executed": None, "session": await get_session()}

            return {
                "response": (
                    "Je n'ai pas GROQ configuré.\n"
                    "Commande disponible: `analyze`, `fix gitignore`, `push`.\n"
                    "Donne d'abord: le chemin (ex: C:\\Users\\...\\mon-projet) et le remote .git (ex: https://.../repo.git)."
                ),
                "tool_executed": None,
                "session": session,
            }

        t = text.lower()

        # If the user pasted a tool JSON by mistake (sometimes with extra text),
        # execute it and return a normal answer. This avoids the UI showing raw tool payloads.
        if "{" in text and '"tool"' in text:
            try:
                stripped = text.strip()
                first = stripped.find("{")
                last = stripped.rfind("}")
                if first == -1 or last == -1 or last <= first:
                    raise ValueError("no_json_object_detected")
                tool_data = json.loads(stripped[first : last + 1])
                tool_name = tool_data.get("tool")
                params = tool_data.get("params") or {}
                if tool_name == "analyze_project":
                    path = params.get("path") or _ui_session.get("local_path")
                    if not path:
                        return {"response": "❌ Donne-moi d'abord le chemin du dossier.", "tool_executed": None, "session": session}
                    result = analyze_project(path)
                    _ui_session["last_analysis"] = result
                    tool_executed = {"name": "analyze_project", "result": json.dumps(result, ensure_ascii=False)}
                    return {
                        "response": f"✅ Analyse terminée. Problèmes trouvés: {len(result.get('issues') or [])}",
                        "tool_executed": tool_executed,
                        "session": await get_session(),
                    }
                if tool_name == "fix_gitignore":
                    path = params.get("path") or _ui_session.get("local_path")
                    if not path:
                        return {"response": "❌ Donne-moi d'abord le chemin du dossier.", "tool_executed": None, "session": session}
                    result = fix_gitignore(path)
                    tool_executed = {"name": "fix_gitignore", "result": json.dumps(result, ensure_ascii=False)}
                    return {"response": f"✅ {result.get('msg','')}", "tool_executed": tool_executed, "session": await get_session()}
            except Exception:
                pass

        # In LLM mode we still execute “immediate” actions deterministically for reliability,
        # then we ask the LLM to explain the result interactively.
        allow_git_push = bool(re.search(r"\b(push|pusher|envoi|envoie)\b", t))
        if any(x in t for x in ["analyze", "analyse", "scan", "check", "analyser"]):
            path = _ui_session.get("local_path")
            if not path:
                return {"response": "❌ Donne-moi d'abord le chemin du dossier (ex: C:\\Users\\...\\mon-projet).", "tool_executed": None, "session": session}
            result = analyze_project(path)
            _ui_session["last_analysis"] = result
            tool_executed = {"name": "analyze_project", "result": json.dumps(result, ensure_ascii=False)}
            return {"response": "✅ Analyse terminée.", "tool_executed": tool_executed, "session": await get_session()}

        if ("fix" in t and "gitignore" in t) or ("gitignore" in t and "fix" in t) or t.strip() == "fix gitignore":
            path = _ui_session.get("local_path")
            if not path:
                return {"response": "❌ Donne-moi d'abord le chemin du dossier.", "tool_executed": None, "session": session}
            result = fix_gitignore(path)
            tool_executed = {"name": "fix_gitignore", "result": json.dumps(result, ensure_ascii=False)}
            return {"response": f"✅ .gitignore appliqué.\n{result.get('msg','')}", "tool_executed": tool_executed, "session": await get_session()}

        if "push" in t or "pusher" in t or "envoi" in t or "envoie" in t:
            path = _ui_session.get("local_path")
            remote = _ui_session.get("remote_url")
            if not path or not remote:
                return {"response": "❌ J'ai besoin du chemin local et du remote Git (URL .git).", "tool_executed": None, "session": session}
            if not allow_git_push:
                return {"response": "⚠️ Push non autorisé. Dis-moi clairement: push/pusher.", "tool_executed": None, "session": session}
            _ui_session["push_flow"]["state"] = "awaiting_branch"
            _ui_session["push_flow"]["target_branch"] = None
            _ui_session["push_flow"]["commit_message"] = None
            return {"response": "Étape 1/3: sur quelle branche tu veux pousser ? (ex: `demo-branch` ou `main`)\nRépond juste par le nom.", "tool_executed": None, "session": await get_session()}

        # LLM mode: tool calling via JSON, then we execute tools on backend.
        llm = LLMClient(api_key=groq_key, base_url=settings.llm_base_url, model=settings.llm_model)

        def _detect_language(user_text: str) -> str:
            if re.search(r"[\u0600-\u06FF]", user_text):
                return "ar"
            if re.search(r"\b(bonjour|merci|comment|fran[cç]ais)\b", user_text.lower()):
                return "fr"
            if re.search(r"[A-Za-z]", user_text) and "je " in user_text.lower():
                return "fr"
            return "fr"

        language = _detect_language(text)

        system_prompt = f"""
Tu es GitFlow Guardian (interface interactive).
Langue de réponse: {language}.

Tu peux appeler ces TOOLS en répondant UNIQUEMENT avec JSON au format:
{{"tool":"tool_name","params":{{...}}}}

TOOLS:
- analyze_project: params={{"path": "..."}} (path optionnel, sinon utilise session local_path)
- fix_gitignore: params={{"path": "..."}} (path optionnel)
- git_push: params={{"path":"...", "remote":"...", "message":"..."}} (NE FAIS PAS git_push sauf si l'utilisateur a écrit clairement push/pusher/envoie)

Sinon, répond en texte normal (sans JSON).
"""

        context = {
            "local_path": _ui_session.get("local_path"),
            "remote_url": _ui_session.get("remote_url"),
            "last_analysis": _ui_session.get("last_analysis"),
            "history_len": len(_ui_session.get("history") or []),
        }

        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system_prompt.strip()},
            {"role": "user", "content": f"Session context: {json.dumps(context, ensure_ascii=False)}\nUser message: {text}"},
        ]

        # Keep short; UI does not require deep history.
        try:
            raw = await llm.chat_completion(messages=messages, response_format=None)
            raw_str = raw.strip()
        except Exception as e:
            # UI expects JSON. Never crash endpoint because of Groq errors.
            err = str(e)
            return {
                "response": (
                    "⚠️ Erreur Groq/LLM.\n"
                    "Vérifie `LLM_MODEL` dans `.env` (un modèle peut être décommissionné) et `GROQ_API_KEY`.\n\n"
                    f"Erreur technique: {err[:350]}"
                ),
                "tool_executed": None,
                "session": await get_session(),
            }

        # Try tool call parsing.
        tool_executed: Optional[dict[str, Any]] = None
        if raw_str.startswith("{"):
            try:
                tool_data = json.loads(raw_str)
                tool_name = tool_data.get("tool")
                params = tool_data.get("params") or {}
                if tool_name == "analyze_project":
                    path = params.get("path") or _ui_session.get("local_path")
                    if not path:
                        raise ValueError("missing path")
                    result = analyze_project(path)
                    _ui_session["last_analysis"] = result
                    tool_executed = {"name": "analyze_project", "result": json.dumps(result, ensure_ascii=False)}
                elif tool_name == "fix_gitignore":
                    path = params.get("path") or _ui_session.get("local_path")
                    if not path:
                        raise ValueError("missing path")
                    result = fix_gitignore(path)
                    tool_executed = {"name": "fix_gitignore", "result": json.dumps(result, ensure_ascii=False)}
                elif tool_name == "git_push":
                    if not allow_git_push:
                        raise ValueError("push not explicitly requested")
                    path = params.get("path") or _ui_session.get("local_path")
                    remote = params.get("remote") or _ui_session.get("remote_url")
                    if not path or not remote:
                        raise ValueError("missing path or remote")
                    _ui_session["push_flow"]["state"] = "awaiting_branch"
                    _ui_session["push_flow"]["target_branch"] = None
                    _ui_session["push_flow"]["commit_message"] = None
                    return {
                        "response": "Étape 1/3: sur quelle branche tu veux pousser ? (ex: `demo-branch` ou `main`)\nRépond juste par le nom.",
                        "tool_executed": None,
                        "session": await get_session(),
                    }
                else:
                    tool_name = None

                if tool_executed:
                    # Ask LLM to explain tool result to user.
                    explain_messages: list[dict[str, Any]] = [
                        {"role": "system", "content": "Explain the tool result clearly and propose next steps. Keep it concise."},
                        {"role": "user", "content": f"Tool result (JSON string): {tool_executed['result']}\nOriginal user message: {text}"},
                    ]
                    try:
                        final = await llm.chat_completion(messages=explain_messages, response_format=None)
                        final_text = final.strip()
                    except Exception as e:
                        final_text = (
                            "Tool exécuté.\n"
                            f"Résultat:\n{tool_executed['result']}\n\n"
                            f"(Groq explanation error: {str(e)[:180]})"
                        )
                    return {"response": final_text, "tool_executed": tool_executed, "session": await get_session()}
            except Exception:
                # If tool parsing/execution fails, fall back to raw LLM text.
                pass

        return {"response": raw_str, "tool_executed": None, "session": await get_session()}
    except Exception as e:
        # Last-resort handler so the frontend always receives JSON.
        return {
            "response": f"⚠️ Erreur backend: {type(e).__name__}: {str(e)[:300]}",
            "tool_executed": None,
            "session": await get_session(),
        }

