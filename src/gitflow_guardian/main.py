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
    m2 = re.search(r"\b(feature/[A-Za-z0-9._/-]+|bugfix/[A-Za-z0-9._/-]+|hotfix/[A-Za-z0-9._/-]+|main|master)\b", text)
    if m2:
        return m2.group(1)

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
                        "response": "Sur quelle branche tu veux pousser ? Exemple: `feature/demo-branch` ou `main`.",
                        "tool_executed": None,
                        "session": await get_session(),
                    }
                _ui_session["push_flow"]["target_branch"] = branch
                _ui_session["push_flow"]["state"] = "awaiting_commit"
                return {
                    "response": (
                        f"Ok branche: `{branch}`.\n"
                        "Message de commit:\n"
                        "- soit tu donnes un message: `commit: ton message`\n"
                        "- soit tu dis que le bot le génère: `gen`"
                    ),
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
                return {"response": "Je n'ai pas compris. Réponds `commit: ...` ou `gen`.", "tool_executed": None, "session": await get_session()}

            target_branch = _ui_session["push_flow"].get("target_branch")
            if not target_branch:
                _ui_session["push_flow"] = {"state": None, "target_branch": None, "commit_message": None}
                return {"response": "Erreur push_flow: branche manquante. Réessaie `push`.", "tool_executed": None, "session": await get_session()}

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
                return {"response": "Ok. Sur quelle branche tu veux pousser ? Exemple: `feature/demo-branch` ou `main`.", "tool_executed": None, "session": await get_session()}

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
            return {"response": "Ok. Sur quelle branche tu veux pousser ? Exemple: `feature/demo-branch` ou `main`.", "tool_executed": None, "session": await get_session()}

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
                        "response": "Ok. Sur quelle branche tu veux pousser ? Exemple: `feature/demo-branch` ou `main`.",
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

