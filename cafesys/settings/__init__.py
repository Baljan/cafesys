# -*- coding: utf-8 -*-
import dj_database_url
import os
import stripe
import warnings
from django.contrib.messages import constants as message_constants

import environ

IS_HEROKU = "DYNO" in os.environ

env = environ.Env()

ROOT_DIR = environ.Path(__file__) - 3  # (/a/b/myfile.py - 3 = /)
APPS_DIR = ROOT_DIR.path("cafesys")
ENV_FILE = ROOT_DIR.path(env.str("ENV_FILE", default=".env"))

# Ignores warnings if .env does not exist
# https://docs.python.org/3/library/warnings.html#temporarily-suppressing-warnings
with warnings.catch_warnings():
    warnings.simplefilter("ignore")
    env.read_env(str(ENV_FILE))

DEBUG = env.bool("DJANGO_DEBUG")
SECRET_KEY = env.str("DJANGO_SECRET_KEY")

CACHE_BACKEND = env.str("REDIS_URL" if IS_HEROKU else "DJANGO_REDIS_URL", default="")

ADMINS = []

MANAGERS = ADMINS

ALLOWED_HOSTS = ("*",)

MAX_CONN_AGE = 600


DATABASES = {}


if IS_HEROKU:
    # Configure Django for DATABASE_URL environment variable.
    DATABASES["default"] = dj_database_url.config(
        conn_max_age=MAX_CONN_AGE, ssl_require=True
    )
# DATABASES["default"] = env.db_url("DJANGO_DATABASE_URL")
# )
else:
    DATABASES["default"] = env.db_url("DJANGO_DATABASE_URL")

CACHES = {
    "default": {
        "BACKEND": "django_redis.cache.RedisCache",
        "LOCATION": CACHE_BACKEND,
        "OPTIONS": {
            "CLIENT_CLASS": "django_redis.client.DefaultClient",
            "CONNECTION_POOL_KWARGS": {"ssl_cert_reqs": None},  # needed for heroku
        }
        if IS_HEROKU
        else {
            "CLIENT_CLASS": "django_redis.client.DefaultClient",
        },
    }
}

SESSION_ENGINE = "django.contrib.sessions.backends.cache"
# Renamed so stale host-only "baljansessid" cookies can't shadow the .baljan.org one.
SESSION_COOKIE_NAME = "baljansession"
SESSION_EXPIRE_AT_BROWSER_CLOSE = True

DEFAULT_AUTO_FIELD = "django.db.models.AutoField"

# Local time zone for this installation. Choices can be found here:
# http://www.postgresql.org/docs/8.1/static/datetime-keywords.html#DATETIME-TIMEZONE-SET-TABLE
# although not all variations may be possible on all operating systems.
# If running in a Windows environment this must be set to the same as your
# system time zone.
TIME_ZONE = "Europe/Stockholm"

USE_L10N = True

DATE_FORMAT = "Y-m-d"
DATETIME_FORMAT = "Y-m-d H:i"
TIME_FORMAT = "H:i"

SITE_ID = 1

USE_I18N = True
LANGUAGE_CODE = "sv"
LANGUAGES = (
    ("sv", "Svenska"),
    ("en", "English"),
)
LOCALE_PATHS = (str(APPS_DIR + "locale"),)

MEDIA_ROOT = str(APPS_DIR + "media")
MEDIA_URL = "/media/"
STATIC_ROOT = str(APPS_DIR + "collected-static")
STATIC_URL = "/static/"

# APPEND_SLASH = False

# Django-sass-processor
STATICFILES_FINDERS = [
    "django.contrib.staticfiles.finders.FileSystemFinder",
    "django.contrib.staticfiles.finders.AppDirectoriesFinder",
    "sass_processor.finders.CssFinder",
]

SASS_PROCESSOR_ENABLED = True
SASS_OUTPUT_STYLE = "compressed" if IS_HEROKU else "expanded"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "APP_DIRS": True,
        "DIRS": [],
        "OPTIONS": {
            "context_processors": [
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "django.template.context_processors.request",
                "social_django.context_processors.backends",
                "social_django.context_processors.login_redirect",
                "cafesys.baljan.ctx.actions",
                "cafesys.baljan.ctx.common",
            ]
        },
    },
]

# CRISPY_TEMPLATE_PACK = 'uni_form'

MIDDLEWARE = [
    "corsheaders.middleware.CorsMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "livereload.middleware.LiveReloadScript",
    "cafesys.baljan.gdpr.ConsentRedirectionMiddleware",
    "rollbar.contrib.django.middleware.RollbarNotifierMiddleware",
    "cafesys.baljan.gdpr.LegalConsentMiddleware",
]

ROOT_URLCONF = "cafesys.urls"

INSTALLED_APPS = [
    # Project
    # Must come before admin app to override login template
    "cafesys.baljan.apps.BaljanConfig",
    # Django
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.sites",
    "django.contrib.messages",
    "django.contrib.humanize",
    "django.contrib.staticfiles",
    # external
    "django_celery_beat",
    "django_extensions",
    "crispy_forms",
    "crispy_bootstrap5",
    "django_filters",
    "social_django",
    "sass_processor",
    "livereload",
    "anymail",
]

CRISPY_ALLOWED_TEMPLATE_PACKS = "bootstrap5"
CRISPY_TEMPLATE_PACK = "bootstrap5"

MESSAGE_STORAGE = "django.contrib.messages.storage.session.SessionStorage"
# Override the message tags who have names that don't match with bootstrap
MESSAGE_TAGS = {message_constants.DEBUG: "light", message_constants.ERROR: "danger"}

ABSOLUTE_URL_OVERRIDES = {
    "auth.user": lambda o: "/baljan/user/%s" % o.id,
    "auth.group": lambda o: "/baljan/group/%s" % o.name,
}

AUTHENTICATION_BACKENDS = (
    "social_liu.LiuBackend",
    "django.contrib.auth.backends.ModelBackend",
)

SOCIAL_AUTH_PIPELINE = (
    # Get the social uid from LiU. The uid is the unique identifier of the given user in the provider.
    "social_core.pipeline.social_auth.social_uid",
    # Checks if the current social-account is already associated in the site.
    "social_core.pipeline.social_auth.social_user",
    # Censors some fields based on GDPR status
    "cafesys.baljan.gdpr.legal_social_details",
    # Make up a username for this person, appends a random string at the end if there's any collision.
    "social_core.pipeline.user.get_username",
    # Associates the current social details with another user account with a similar email address.
    "social_core.pipeline.social_auth.associate_by_email",
    # Remove email if GDPR status says so.
    "cafesys.baljan.gdpr.clean_social_details",
    # Create a user account if we haven't found one yet.
    "social_core.pipeline.user.create_user",
    # If user has not consented to GDPR set anonymous username
    "cafesys.baljan.gdpr.set_anonymous_username",
    # Create the record that associates the social account with the user.
    "social_core.pipeline.social_auth.associate_user",
    # Populate the extra_data field in the social record with the values
    # specified by settings (and the default ones like access_token, etc).
    "social_core.pipeline.social_auth.load_extra_data",
    # Update the user record with any changed info from the auth service.
    "social_core.pipeline.user.user_details",
    # Turn inhopp booked from Slack before the account existed into sign-ups.
    "cafesys.baljan.inhopp.claim_pending_signups",
)

SOCIAL_AUTH_LIU_KEY = env.str("AUTH_LIU_CLIENT_ID", default="")
SOCIAL_AUTH_LIU_SECRET = env.str("AUTH_LIU_CLIENT_SECRET", default="")
SOCIAL_AUTH_LIU_SCOPE = env.list("AUTH_LIU_RESOURCE", default=[])
# Tolerate clock skew between LiU ADFS and our server when validating token times.
SOCIAL_AUTH_LIU_LEEWAY = 15
# Remove "email" from protected fields on a User.
SOCIAL_AUTH_NO_DEFAULT_PROTECTED_USER_FIELDS = True
SOCIAL_AUTH_PROTECTED_USER_FIELDS = (
    "username",
    "id",
    "pk",
    "password",
    "is_active",
    "is_staff",
    "is_superuser",
)

# To allow login from other allowed origins
CORS_ALLOW_CREDENTIALS = True

EMAIL_CONFIRMATION_DAYS = 2
EMAIL_DEBUG = True
CONTACT_EMAIL = "styrelsen@baljan.org"
# Where catering orders land, and where the decision answers in the same thread.
CATERING_EMAIL = "bestallning@baljan.org"
ADMIN_EMAIL = "1337@baljan.org"
# List-ID of the Google group whose mail is posted to Slack.
SUPPORT_LIST_ID = "1337.baljan.org"
CONTACT_PHONE = "0766860043"
USER_EMAIL_DOMAIN = "student.liu.se"
SITE_NAME = "Sektionscafé Baljan"
LOGIN_URL = "/auth/login/liu/"
LOGOUT_URL = "/auth/logout/"
LOGIN_REDIRECT_URL = "/"

# _EMAIL_CONFIG = env.email_url("DJANGO_EMAIL_URL")
# # EMAIL_BACKEND = _EMAIL_CONFIG.get("EMAIL_BACKEND")
# EMAIL_HOST = _EMAIL_CONFIG.get("EMAIL_HOST")
# EMAIL_HOST_USER = _EMAIL_CONFIG.get("EMAIL_HOST_USER")
# EMAIL_HOST_PASSWORD = _EMAIL_CONFIG.get("EMAIL_HOST_PASSWORD")
# EMAIL_PORT = _EMAIL_CONFIG.get("EMAIL_PORT")
# EMAIL_USE_TLS = _EMAIL_CONFIG.get("EMAIL_USE_TLS", True)
DEFAULT_FROM_EMAIL = "cafesys@baljan.org"
REPLY_TO_EMAIL = "Personalis <personalis@baljan.org>"

ANYMAIL = {
    "MAILGUN_API_KEY": env.str("MAILGUN_API_KEY", default=""),
    "MAILGUN_SENDER_DOMAIN": env.str("MAILGUN_SENDER_DOMAIN", default=""),
    "MAILGUN_API_URL": "https://api.eu.mailgun.net/v3",  # EU server, very important
}
SERVER_EMAIL = "cafesys@baljan.org"

WORKER_COOLDOWN_SECONDS = 60  # 1 minute cooldown

BOARD_GROUP = "styrelsen"
WORKER_GROUP = "jobbare"
SUBSTITUTE_GROUP = "inhoppare"
NEW_WORKER_GROUP = "_nya-jobbare"
OLDIE_GROUP = "_gamlingar"
PSEUDO_GROUP_FORMAT = "_%s"


DEBUG_TOOLBAR_CONFIG = {
    "INTERCEPT_REDIRECTS": False,
}

STATS_CACHE_KEY = "baljan.stats"
# How long the stats data live in the cache
STATS_CACHE_TTL = 24 * 60 * 60  # seconds

CELERY_BROKER_URL = CACHE_BACKEND
CELERY_TASK_SERIALIZER = "json"
CELERY_ACCEPT_CONTENT = ["json"]
CELERY_BEAT_SCHEDULER = "django_celery_beat.schedulers:DatabaseScheduler"
# Added to the ones in the database when the worker starts
CELERY_BEAT_SCHEDULE = {
    "check_blipps": {
        "task": "cafesys.baljan.tasks.check_blipps",
        "schedule": 5 * 60,
        # Checking twice after a pause says nothing new
        "options": {"expires": 5 * 60},
    },
}

SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
# SECURE_SSL_REDIRECT = False
# SECURE_SSL_REDIRECT needs to be false when running locally but true when deployed
# Deafult value False, but when deployed it fetches DJANGO_SSL_REDIRECT from conf vars
# on heroku which defines it as true
SECURE_SSL_REDIRECT = env.bool("DJANGO_SECURE_SSL_REDIRECT", default=False)

SLACK_BOT_TOKEN = env.str("SLACK_BOT_TOKEN", default=None)
SLACK_SIGNING_SECRET = env.str("SLACK_SIGNING_SECRET", default=None)
SLACK_PHONE_WEBHOOK_URL = env.str("SLACK_PHONE_WEBHOOK_URL", default=None)
SLACK_SUPPORT_WEBHOOK_URL = env.str("SLACK_SUPPORT_WEBHOOK_URL", default=None)
# Told when a blipp goes quiet while its café is open. Empty turns that off.
SLACK_BLIPP_WEBHOOK_URL = env.str("SLACK_BLIPP_WEBHOOK_URL", default="")
SLACK_INHOPP_CHANNEL_ID = env.str("SLACK_INHOPP_CHANNEL_ID", default=None)


VERIFY_46ELKS_IP = True

ROLLBAR = {
    "access_token": env.str("ROLLBAR_ACCESS_TOKEN", default=""),
    "environment": "development" if DEBUG else "production",
    "root": ROOT_DIR,
    # They may hold the token of a blipp, with which anybody's card can be charged
    "locals": {"enabled": False},
}


# Google Auth Shizz
GOOGLE_PROJECT_ID = env.str("GOOGLE_PROJECT_ID", default="")
GOOGLE_PRIVATE_KEY = env.str("GOOGLE_PRIVATE_KEY", multiline=True, default="")
GOOGLE_CLIENT_EMAIL = env.str("GOOGLE_CLIENT_EMAIL", default="")
GOOGLE_TOKEN_URI = env.str("GOOGLE_TOKEN_URI", default="")
GOOGLE_PUBSUB_TOPIC = env.str("GOOGLE_PUBSUB_TOPIC", default="")
GOOGLE_CACHE_KEY = "google_watch_config"

# The calendar approved catering orders are written to. Empty switches the
# whole sync off, which is what dev and the tests run with: nothing reaches
# Google until this is set. The calendar has to be shared with
# GOOGLE_CLIENT_EMAIL, with "make changes to events".
GOOGLE_CALENDAR_ID = env.str("GOOGLE_CALENDAR_ID", default="")

# Where uploaded blipp themes are stored. The token is a fine-grained one that
# can write contents in that repo and nothing else. Empty turns uploads off.
BLIPP_THEMES_REPO = env.str("BLIPP_THEMES_REPO", default="Baljan/blipp-teman")
BLIPP_THEMES_TOKEN = env.str("BLIPP_THEMES_TOKEN", default="")
BLIPP_THEMES_URL = env.str(
    "BLIPP_THEMES_URL", default="https://baljan.github.io/blipp-teman"
)
BLIPP_THEMES_API = env.str("BLIPP_THEMES_API", default="https://api.github.com")

GOOGLE_SERVICE_ACCOUNT_INFO = {
    "project_id": GOOGLE_PROJECT_ID,
    "private_key": GOOGLE_PRIVATE_KEY,
    "client_email": GOOGLE_CLIENT_EMAIL,
    "token_uri": GOOGLE_TOKEN_URI,
}

stripe.api_key = env.str("STRIPE_API_KEY", default="")
STRIPE_ENDPOINT_SECRET = env.str("STRIPE_ENDPOINT_SECRET", default="")

BALANCE_WARNING_LIMIT = 1500
