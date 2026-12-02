"""Settings shared by every environment. Environment-specific files import from here."""

import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent.parent

# Local .env is optional; real deployments set variables in the host's config.
load_dotenv(BASE_DIR / ".env")


def env_list(name, default=""):
    """Read a comma separated environment variable into a list of non-empty strings."""
    return [item.strip() for item in os.environ.get(name, default).split(",") if item.strip()]


SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY", "")

GOOGLE_OAUTH_CLIENT_ID = os.environ.get("GOOGLE_OAUTH_CLIENT_ID", "")
GOOGLE_OAUTH_CLIENT_SECRET = os.environ.get("GOOGLE_OAUTH_CLIENT_SECRET", "")
GOOGLE_LOGIN_ENABLED = bool(GOOGLE_OAUTH_CLIENT_ID and GOOGLE_OAUTH_CLIENT_SECRET)

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.humanize",
    "allauth",
    "allauth.account",
    "allauth.socialaccount",
    "allauth.socialaccount.providers.google",
    # Project apps, one per product feature.
    "accounts",
    "fleet",
    "policies",
    "benchmarks",
    "intelligence",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "allauth.account.middleware.AccountMiddleware",
    "accounts.middleware.LoginRequiredMiddleware",
]

# Paths reachable without a session. API views under /api/ authenticate
# themselves and answer 401 JSON instead of redirecting to the login page.
PUBLIC_PATH_PREFIXES = (
    "/accounts/login/",
    "/accounts/signup/",
    "/oauth/",
    "/admin/",
    "/api/",
    "/healthz/",
    "/static/",
    "/favicon.ico",
)

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "accounts.context_processors.workspace",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        # Several agents report at once. WAL lets pages read while one report writes,
        # busy_timeout makes a second writer wait (up to 20 s) instead of failing with
        # "database is locked", and IMMEDIATE takes the write lock when a transaction
        # starts, so a transaction never fails while upgrading a read lock to a write.
        # synchronous=NORMAL is safe with WAL; a power cut can lose the last commits,
        # not corrupt the file. Throughput is still about one writer at a time.
        "OPTIONS": {
            "init_command": "PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; PRAGMA busy_timeout=20000;",
            "transaction_mode": "IMMEDIATE",
        },
        # MEMORYOS_DB_PATH points a run at another SQLite file, for example a scratch
        # copy for a lab check, so the main database is never touched.
        "NAME": os.environ.get("MEMORYOS_DB_PATH") or BASE_DIR / "db.sqlite3",
    }
}

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

AUTHENTICATION_BACKENDS = [
    "django.contrib.auth.backends.ModelBackend",
    "allauth.account.auth_backends.AuthenticationBackend",
]

LOGIN_URL = "accounts:login"
LOGIN_REDIRECT_URL = "fleet:dashboard"
LOGOUT_REDIRECT_URL = "accounts:login"

# allauth is used only for Google sign-in; username/password auth uses Django's own forms.
ACCOUNT_EMAIL_VERIFICATION = "none"
ACCOUNT_LOGIN_METHODS = {"username"}
ACCOUNT_SIGNUP_FIELDS = ["username*", "password1*", "password2*"]
SOCIALACCOUNT_AUTO_SIGNUP = True
SOCIALACCOUNT_LOGIN_ON_GET = False
SOCIALACCOUNT_PROVIDERS = {
    "google": {
        "SCOPE": ["profile", "email"],
        "AUTH_PARAMS": {"access_type": "online"},
        "APPS": (
            [
                {
                    "client_id": GOOGLE_OAUTH_CLIENT_ID,
                    "secret": GOOGLE_OAUTH_CLIENT_SECRET,
                    "key": "",
                }
            ]
            if GOOGLE_LOGIN_ENABLED
            else []
        ),
    }
}

LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True

STATIC_URL = "/static/"
STATICFILES_DIRS = [BASE_DIR / "static"]
STATIC_ROOT = BASE_DIR / "staticfiles"

STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
}

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "memoryos",
    }
}

MESSAGE_STORAGE = "django.contrib.messages.storage.session.SessionStorage"

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {"plain": {"format": "%(asctime)s %(levelname)s %(name)s: %(message)s"}},
    "handlers": {"console": {"class": "logging.StreamHandler", "formatter": "plain"}},
    "loggers": {
        "memoryos": {"handlers": ["console"], "level": "INFO", "propagate": False},
    },
}

# ---------------------------------------------------------------------------
# MemoryOS settings
# ---------------------------------------------------------------------------

# Trained forecaster artifacts live here (gitignored, rebuilt by `train_forecaster`).
MEMORYOS_MODEL_DIR = BASE_DIR / "var" / "models"

# Language model for the policy compiler and explanations.
MEMORYOS_LLM_MODEL = os.environ.get("MEMORYOS_LLM_MODEL", "claude-opus-5-5")
MEMORYOS_LLM_TIMEOUT_SECONDS = float(os.environ.get("MEMORYOS_LLM_TIMEOUT_SECONDS", "25"))

def env_int(name, default):
    """Read a whole number from the environment, or the default when unset or not a number."""
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


# Requests per window, per user (AI) or per agent key (ingest).
MEMORYOS_AI_RATE_LIMIT = (20, 60)          # 20 requests per 60 seconds
MEMORYOS_AI_DAILY_LIMIT = (200, 86400)     # 200 requests per day
MEMORYOS_INGEST_RATE_LIMIT = (120, 60)     # an agent posts every 10 s; leave slack
MEMORYOS_PUBLIC_API_RATE_LIMIT = (30, 60)  # per client IP

# Paid language-model calls in the last 24 hours, counted from the AI audit table
# (so the caps hold across processes). Once a cap is reached, AI requests wait.
MEMORYOS_AI_WORKSPACE_DAILY_MODEL_CALLS = env_int("MEMORYOS_AI_WORKSPACE_DAILY_MODEL_CALLS", 400)
MEMORYOS_AI_GLOBAL_DAILY_MODEL_CALLS = env_int("MEMORYOS_AI_GLOBAL_DAILY_MODEL_CALLS", 2000)

# Sign-in and sign-up throttles, per client IP (and per username for failed sign-ins).
MEMORYOS_LOGIN_RATE_LIMIT = (30, 300)          # sign-in attempts per IP per 5 minutes
MEMORYOS_LOGIN_FAILURE_LIMIT = (10, 900)       # failed sign-ins per username per 15 minutes
MEMORYOS_SIGNUP_RATE_LIMIT = (5, 3600)         # new accounts per IP per hour

# Requests that run the digital twin inside the web request (benchmarks, advances,
# policy CI, new twins, demo fleets) share one budget per user and per workspace.
MEMORYOS_SIMULATION_RATE_LIMITS = {
    "user": [(12, 60), (400, 86400)],
    "workspace": [(24, 60), (800, 86400)],
}
MEMORYOS_MAX_HOSTS_PER_WORKSPACE = env_int("MEMORYOS_MAX_HOSTS_PER_WORKSPACE", 50)

# Telemetry older than this many ticks behind a host's current tick is deleted
# (4320 ticks is 12 hours, the longest window any chart or replay reads).
MEMORYOS_SAMPLE_RETENTION_TICKS = 4320

# Number of reverse proxies in front of the app that append the client address to
# X-Forwarded-For (1 on Render or PythonAnywhere). 0 means use REMOTE_ADDR only.
MEMORYOS_TRUSTED_PROXY_COUNT = env_int("MEMORYOS_TRUSTED_PROXY_COUNT", 0)

# Upper bounds that keep synchronous simulations inside a web request budget.
MEMORYOS_MAX_BENCHMARK_VMS = 80
MEMORYOS_MAX_BENCHMARK_TICKS = 2160
MEMORYOS_MAX_ADVANCE_TICKS = 720
