# Local
from .base import *  # noqa
from .base import env

# GENERAL
# ------------------------------------------------------------------------------
# https://docs.djangoproject.com/en/dev/ref/settings/#debug
DEBUG = True
# https://docs.djangoproject.com/en/dev/ref/settings/#secret-key
SECRET_KEY = env(
    "DJANGO_SECRET_KEY",
    default="qP6NoEnooFQbHwLgJOybHGpndYrzps9Vjv4Q486FuLIUs2y6QYimmMzO53AtkA3F",
)
# https://docs.djangoproject.com/en/dev/ref/settings/#allowed-hosts
ALLOWED_HOSTS = ["localhost", "0.0.0.0", "127.0.0.1", "*"]

# CACHES
# ------------------------------------------------------------------------------
# https://docs.djangoproject.com/en/dev/ref/settings/#caches
CACHES = {
    "default": {
        "BACKEND": "django_redis.cache.RedisCache",
        "LOCATION": env("REDIS_URL"),
        "OPTIONS": {"CLIENT_CLASS": "django_redis.client.DefaultClient"},
    }
}

# TEMPLATES
# ------------------------------------------------------------------------------
# https://docs.djangoproject.com/en/dev/ref/settings/#templates
TEMPLATES[0]["OPTIONS"]["debug"] = DEBUG  # noqa F405

# EMAIL
# ------------------------------------------------------------------------------
# https://docs.djangoproject.com/en/dev/ref/settings/#email-host
EMAIL_HOST = env("EMAIL_HOST", default="squarelet_mailhog")
# https://docs.djangoproject.com/en/dev/ref/settings/#email-port
EMAIL_PORT = 1025

# django-debug-toolbar
# ------------------------------------------------------------------------------
DEBUG_TOOLBAR_CONFIG = {
    "INTERCEPT_REDIRECT": False,
    "SHOW_TEMPLATE_CONTEXT": True,
    "SHOW_TOOLBAR_CALLBACK": lambda _: not env.bool("DISABLE_DEBUG_TOOLBAR", False),
}

# Celery
# ------------------------------------------------------------------------------
# http://docs.celeryproject.org/en/latest/userguide/configuration.html#std:setting-task_always_eager
CELERY_ALWAYS_EAGER = False

# Your stuff...
# ------------------------------------------------------------------------------

# Important: for development only
# Allows for csrf cookie to be embedded in POST request headers
# This potentially will be necessary in prod as well
# Note that Django says that this is NOT a security vulnerability,
# and setting this to True would not have any meaningful security benefit.
CSRF_TRUSTED_ORIGINS = ["http://dev.squarelet.com"]
CSRF_COOKIE_HTTPONLY = False

DJANGO_VITE = {
    "default": {
        "dev_mode": DEBUG,
        "dev_server_port": 4200,
        "manifest_path": str(ROOT_DIR.path("frontend/dist/manifest.json")),
    }
}

ENABLE_SOCIAL_LOGINS = env.bool("ENABLE_SOCIAL_LOGINS", default=True)

# Disable allauth rate limiting in local development to avoid 429s during e2e tests
ACCOUNT_RATE_LIMITS = False
