# Deploying MemoryOS

The app is a standard Django 5.2 project with SQLite, so any Python host works.
This guide covers PythonAnywhere (primary) and Render (alternative).

## What production needs

| Item | Value |
|---|---|
| Python | 3.11 |
| Settings | `DJANGO_SETTINGS_MODULE=config.settings.production` |
| Required secrets | `DJANGO_SECRET_KEY`, `DJANGO_ALLOWED_HOSTS` |
| Optional | `ANTHROPIC_API_KEY`, `MEMORYOS_LLM_MODEL`, `GOOGLE_OAUTH_CLIENT_ID`, `GOOGLE_OAUTH_CLIENT_SECRET`, `DEMO_PASSWORD`, `MEMORYOS_TRUSTED_PROXY_COUNT` (set to `1` behind the PythonAnywhere or Render proxy so per-IP limits see the real client), `MEMORYOS_AI_WORKSPACE_DAILY_MODEL_CALLS`, `MEMORYOS_AI_GLOBAL_DAILY_MODEL_CALLS`, `MEMORYOS_MAX_HOSTS_PER_WORKSPACE` |
| One-time commands | `migrate`, `collectstatic`, `train_forecaster`, `seed_demo_data` |
| Health check | `GET /healthz/` returns `{"status": "ok", "checks": {...}}` with no secrets |

Production settings refuse to start without the secret key and allowed hosts,
force HTTPS, set secure cookies and HSTS, and serve hashed static files.

## PythonAnywhere

1. **Get the code.** In a Bash console:
   ```bash
   git clone https://github.com/manavi2005/MemoryOS.git
   cd MemoryOS
   mkvirtualenv --python=python3.11 memoryos
   pip install -r requirements.txt
   ```
   (For a private repository, add a GitHub deploy key or use a personal access token.)
2. **Configure secrets.** Create `~/MemoryOS/.env` (never committed):
   ```
   DJANGO_SETTINGS_MODULE=config.settings.production
   DJANGO_SECRET_KEY=<python -c "import secrets; print(secrets.token_urlsafe(50))">
   DJANGO_ALLOWED_HOSTS=<username>.pythonanywhere.com
   ANTHROPIC_API_KEY=<optional>
   DEMO_PASSWORD=<a password for the demo account>
   ```
3. **Prepare the database, static files, and model.**
   ```bash
   python manage.py migrate
   python manage.py collectstatic --noinput
   python manage.py train_forecaster
   python manage.py seed_demo_data --username demo
   python manage.py createsuperuser
   ```
4. **Create the web app.** Web tab: Add a new web app, Manual configuration,
   Python 3.11. Set the virtualenv to `/home/<username>/.virtualenvs/memoryos`.
5. **WSGI file.** Replace the contents of the WSGI configuration file with:
   ```python
   import os
   import sys

   path = "/home/<username>/MemoryOS"
   if path not in sys.path:
       sys.path.insert(0, path)
   os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings.production")

   from django.core.wsgi import get_wsgi_application
   application = get_wsgi_application()
   ```
   `config/settings/base.py` loads `.env` from the project folder, so the secrets
   above are picked up.
6. **Static files.** WhiteNoise serves them from the app. Optionally add a static
   mapping on the Web tab: URL `/static/`, directory `/home/<username>/MemoryOS/staticfiles`.
7. **Reload** the web app and open `https://<username>.pythonanywhere.com/healthz/`.
   Expect `"database": "ok"` and `"forecaster": "ready"`.

**Outbound network on free accounts.** PythonAnywhere free accounts can only reach
allowlisted sites. If `api.anthropic.com` is not reachable, the language features
fall back to the rule parser and template explanations (by design, nothing breaks),
and the UI shows which route served each result. A paid account removes the limit.

### Google sign-in (optional)

1. In Google Cloud Console, create an OAuth client of type "Web application".
2. Authorized redirect URIs:
   - `https://<username>.pythonanywhere.com/oauth/google/login/callback/`
   - `http://127.0.0.1:8000/oauth/google/login/callback/` (local development)
3. Put the client ID and secret in `.env` as `GOOGLE_OAUTH_CLIENT_ID` and
   `GOOGLE_OAUTH_CLIENT_SECRET`, then reload. The "Continue with Google" button
   appears only when both are set.

### Updating

```bash
cd ~/MemoryOS && git pull
workon memoryos && pip install -r requirements.txt
python manage.py migrate && python manage.py collectstatic --noinput
```
Then reload the web app.

## Render (alternative)

- Build command: `pip install -r requirements.txt && python manage.py collectstatic --noinput && python manage.py migrate && python manage.py train_forecaster`
- Start command: `gunicorn config.wsgi --workers 2 --timeout 60`
- Environment: the variables from the table above, plus `DJANGO_ALLOWED_HOSTS=<service>.onrender.com`.
- Note: Render's free disk is ephemeral, so the SQLite database resets on each deploy.
  Attach a persistent disk or move to PostgreSQL for anything beyond a demo.

## Real hosts

On each Linux/KVM server, follow `agent/README.md`: issue an agent key from the
host's page in the console, set `MEMORYOS_AGENT_KEY`, and run
`agent/memoryos_agent.py --config <file>` as a systemd service.
