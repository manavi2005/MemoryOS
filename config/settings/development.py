"""Local development settings."""

from .base import *  # noqa: F401,F403
from .base import SECRET_KEY as _BASE_SECRET_KEY

DEBUG = True

# A fixed, clearly-insecure key so local runs work without a .env file.
SECRET_KEY = _BASE_SECRET_KEY or "dev-only-insecure-key-do-not-use-in-production"

ALLOWED_HOSTS = ["localhost", "127.0.0.1", "[::1]", "testserver"]

# Faster password hashing keeps the test suite quick.
PASSWORD_HASHERS = [
    "django.contrib.auth.hashers.PBKDF2PasswordHasher",
    "django.contrib.auth.hashers.MD5PasswordHasher",
]
