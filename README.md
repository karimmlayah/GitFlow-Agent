# GitFlow Guardian

Prototype autonomous agent that reacts to GitLab webhooks to prevent common Git workflow mistakes.

## What it does (prototype)

- Receives GitLab webhook events (push + merge request)
- Runs validations (branch naming, commit message quality, TODO/debug scan)
- Adds feedback directly back to GitLab (MR notes)

## Quick start

1. Install Python 3.11+
2. Create `.env` from `.env.example`
3. Start the server:

```bash
uvicorn --app-dir src gitflow_guardian.main:app --host 127.0.0.1 --port 8000
```

4. Configure GitLab Project/Group Webhooks to `POST /webhook`.
   - Set `X-Gitlab-Token` to match `GITLAB_WEBHOOK_SECRET`.

## UI de test (optionnel, sans GitLab)
Ce prototype sert une petite interface chat à la racine `/` (si tu as `index.html` dispo).

1. Démarre le serveur (exemple) :
```bash
uvicorn --app-dir src gitflow_guardian.main:app --host 127.0.0.1 --port 8000
```
2. Ouvre dans ton navigateur : `http://127.0.0.1:8000/`
3. Si tu utilises l’`index.html` fourni dans `c:\Users\Mega-PC\Downloads\files\index.html`,
   assure-toi que le fichier existe, sinon définis `UI_INDEX_PATH` dans ton `.env`.
4. Dans l’interface, envoie :
   - `Mon projet est dans: C:\Users\...\mon-projet`
   - `https://.../repo.git` (URL remote en finissant par `.git`)
   - `analyze my project`
   - `fix gitignore`
   - `push` (écris bien “push/pusher/envoie”, sinon le backend refuse par sécurité)

## Demo (no GitLab required)

You can run a local simulation that prints what the agent would do:

```bash
python -c "import sys,asyncio; sys.path.insert(0,'src'); from gitflow_guardian.cli.simulate_demo import main; asyncio.run(main())"
```

## Environment variables

- `GITLAB_WEBHOOK_SECRET` (required): shared secret GitLab sends in `X-Gitlab-Token`
- `GITLAB_PRIVATE_TOKEN` (required): token for GitLab REST API calls
- `GITLAB_API_BASE_URL` (default: `https://gitlab.com/api/v4`)
- `LLM_API_KEY` (required for real LLM calls)
- `LLM_BASE_URL` (default: Groq OpenAI-compatible base URL)
- `LLM_MODEL` (default: `llama-3.3-70b-versatile`)

## Safety flags

Behavior is gated with feature flags (to reduce false positives).

- `AUTO_BRANCH_CREATE` (default: `true`)
- `AUTO_COMMIT_AMEND` (default: `false`)
- `AUTO_CONFLICT_RESOLVE` (default: `false`)
- `AUTO_TEST_GENERATE` (default: `false`)

Note: In this MVP, the agent does not perform automatic conflict resolution or automatic test generation; these flags are included for future extension and are currently ignored.

