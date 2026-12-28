"""The API behind blipp.baljan.org: theme schedule, rank and its admin page.

The blipps themselves authenticate with their token, the admin page with the
ordinary cafesys session and the `baljan.manage_blipp` permission. Which origins
may call this with cookies is decided by CORS_ALLOWED_ORIGINS.
"""

import hashlib
import io
import json
import warnings
from datetime import datetime, time, timedelta
from functools import wraps
from logging import getLogger

from django.conf import settings
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count, F, Q
from django.http import HttpResponse, JsonResponse
from django.middleware.csrf import get_token
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods

from PIL import Image

from . import blipp_draft, github
from .models import (
    BlippConfiguration,
    BlippTheme,
    BlippThemeFile,
    BlippThemeSchedule,
    Order,
)
from .tasks import publish_blipp_theme

logger = getLogger(__name__)

PERMISSION = "baljan.manage_blipp"
STAFF_GROUPS = (settings.BOARD_GROUP, settings.OLDIE_GROUP, settings.WORKER_GROUP)

MAX_FILE_SIZE = 5 * 1024 * 1024
# A small file can hold an image that needs more memory than the iPad has.
MAX_IMAGE_SIDE = 4096
MAX_FRAMES = 500
MAX_ANIMATION_PIXELS = 250_000_000
IMAGE_TYPES = ("png", "jpg", "gif", "webp")
MAX_THEME_SIZE = 25 * 1024 * 1024
MAX_DRAFT_SIZE = 100 * 1024
MAX_THEME_FILES = 100


def configuration_from_request(request):
    """The blipp whose token is in the Authorization header, or None."""
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "token" or not token.strip():
        return None
    return (
        BlippConfiguration.objects.select_related("good")
        .filter(token=token.strip())
        .first()
    )


def today_rank(user):
    """The user's place in today's high score, or None.

    Counts the same way as the high score page: staff and customers compete
    separately, ties share a place, and people who have hidden their profile
    neither get a place nor take one. Unlike stats.Stats this does not load
    every user, since it runs while somebody waits for their coffee.
    """
    if not user.profile.show_profile:
        return None

    is_staff = user.groups.filter(name__in=STAFF_GROUPS).exists()
    staff = User.objects.filter(groups__name__in=STAFF_GROUPS).values("id")
    in_group = Q(user__in=staff)

    today = timezone.localdate()
    start, end = (
        timezone.make_aware(datetime.combine(day, time.min))
        for day in (today, today + timedelta(days=1))
    )
    orders = Order.objects.filter(put_at__gte=start, put_at__lt=end).order_by()

    count = orders.filter(user=user).count()
    if count == 0:
        return None

    rivals = list(
        orders.filter(in_group if is_staff else ~in_group)
        .filter(user__profile__show_profile=True)
        .exclude(user=user)
        .values("user")
        .annotate(num_orders=Count("id"))
        .values_list("num_orders", flat=True)
    )
    better = {n for n in rivals if n > count}
    worse = [n for n in rivals if n < count]
    return {
        "position": len(better) + 1,
        "count": count,
        # Blipps left to reach the place above, None for the leader
        "behind": min(better) - count if better else None,
        # Blipps down to the next person, None if there is nobody below
        "ahead": count - max(worse) if worse else None,
        "tied": count in rivals,
        "group": "staff" if is_staff else "customers",
    }


@require_GET
@never_cache
def schedule(request):
    """Current and coming themes for a blipp, the one that wins first.

    Works without a token too, but then only with what applies to every blipp.
    Comes with the uploaded themes needed, and ?theme= adds one to look at.

    A blipp in use also sends ?version= and ?showing=, which is how the admin
    page knows that it is alive.
    """
    config = configuration_from_request(request)
    if config is not None and "version" in request.GET:
        BlippConfiguration.objects.filter(pk=config.pk).update(
            last_seen=timezone.now(),
            version=_parameter(request, "version", 40),
            showing=_parameter(request, "showing", 64),
        )
    applies = Q(blipp=None)
    if config is not None:
        applies |= Q(blipp=config)

    coming = BlippThemeSchedule.coming(BlippThemeSchedule.objects.filter(applies))
    needed = {entry.theme for entry, _, _ in coming} | {
        _parameter(request, "theme", 64)
    }
    if config is not None:
        needed.add(config.theme_override)
    themes = BlippTheme.objects.filter(name__in=needed, draft__isnull=False)
    return JsonResponse(
        {
            "themes": [
                {
                    "name": t.name,
                    "draft": t.draft,
                    "files": {p: github.file_url(n) for p, n in t.files.items()},
                }
                for t in themes
            ],
            "schedule": [_period_json(*found) for found in coming],
            **(_kiosk_json(config) if config is not None else {}),
        }
    )


def _period_json(entry, start, end):
    return {
        "theme": entry.theme,
        "start": start.isoformat(),
        "end": end.isoformat(),
    }


def _parameter(request, name, max_length):
    # PostgreSQL cannot store or look for a NUL.
    return request.GET.get(name, "").replace("\0", "")[:max_length]


def _kiosk_json(config):
    message = config.current_message()
    until = config.message_until
    return {
        "theme_override": config.theme_override,
        "reload_count": config.reload_count,
        "message": message,
        "message_until": until.isoformat() if message and until else None,
    }


def _error(status, message):
    return JsonResponse({"message": message}, status=status)


def _manager_required(view):
    """Like permission_required, but answers with a status and not a redirect."""

    @wraps(view)
    @never_cache
    def wrapper(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return _error(401, "Du är inte inloggad")
        if not request.user.has_perm(PERMISSION):
            return _error(403, "Du saknar behörighet att hantera blippen")
        return view(request, *args, **kwargs)

    return wrapper


def _body(request):
    try:
        data = json.loads(request.body)
        # What JSON allows but the database does not
        text = json.dumps(data, ensure_ascii=False, allow_nan=False)
        if "\\u0000" in text:
            raise ValueError
        text.encode()
    except (ValueError, RecursionError):
        data = None
    if not isinstance(data, dict):
        raise ValidationError("Felaktig förfrågan")
    return data


def _name(user):
    return (user.get_full_name() or user.username) if user else ""


def _entry_json(entry):
    # Over already if there is no next time
    next_time = (entry.occurrences(timezone.localdate()) or [(entry.start, entry.end)])[
        0
    ]
    return {
        "id": entry.pk,
        "theme": entry.theme,
        "start": entry.start.isoformat(),
        "end": entry.end.isoformat(),
        "blipp": entry.blipp_id,
        "repeat": entry.repeat,
        "next": _period_json(entry, *next_time),
        "by": _name(entry.created_by),
    }


def _blipp_json(config):
    seen = config.last_seen
    message = config.current_message()
    until = config.message_until
    # Never the token: with it anybody could charge other people's cards.
    return {
        "id": config.pk,
        "name": config.name or f"{config.location_name()} #{config.pk}",
        "location": config.location_name(),
        "theme_override": config.theme_override,
        "show_rank": config.show_rank,
        "show_challenge": config.show_challenge,
        "good": config.good.title if config.good else "",
        "price": config.price(),
        "message": message,
        "message_until": until.isoformat() if message and until else None,
        "offline": config.is_offline(),
        # Not the time itself, as the clocks may differ
        "seen_ago": seen and max(0, int((timezone.now() - seen).total_seconds())),
        "version": config.version,
        "showing": config.showing,
    }


def _theme_json(theme):
    if theme.failed:
        status = "failed"
    elif theme.pending_draft is not None:
        status = "publishing"
    else:
        status = "live"
    return {
        "id": theme.pk,
        "name": theme.name,
        "status": status,
        "live": theme.draft is not None,
        "by": _name(theme.updated_by),
    }


def _save_from(request, instance, fields, exclude=None):
    """Set the given fields from the JSON body, validate and save."""
    try:
        data = _body(request)
        for key, attribute in fields.items():
            if key in data:
                setattr(instance, attribute, data[key])
        instance.full_clean(exclude=exclude)
    except ValidationError as e:
        return _error(400, " ".join(e.messages))
    except (TypeError, ValueError):
        return _error(400, "Felaktiga värden")
    instance.save()
    return None


SCHEDULE_FIELDS = {
    "theme": "theme",
    "start": "start",
    "end": "end",
    "blipp": "blipp_id",
    "repeat": "repeat",
}


@require_GET
@_manager_required
def admin_overview(request):
    entries = BlippThemeSchedule.objects.select_related("created_by")
    return JsonResponse(
        {
            # The page is on another host and cannot read the CSRF cookie.
            "csrf_token": get_token(request),
            "user": _name(request.user),
            "blipps": [
                _blipp_json(c)
                for c in BlippConfiguration.objects.select_related("good").order_by(
                    "name"
                )
            ],
            "uploads": github.is_configured(),
            "themes": [
                _theme_json(t)
                for t in BlippTheme.objects.select_related("updated_by").order_by(
                    "name"
                )
            ],
            "schedule": [_entry_json(e) for e in entries],
            # In the same order as the blipps get it, to show what will win.
            "coming": [
                {**_period_json(*found), "blipp": found[0].blipp_id}
                for found in BlippThemeSchedule.coming(entries)
            ],
        }
    )


@require_http_methods(["POST"])
@_manager_required
def admin_schedule_create(request):
    entry = BlippThemeSchedule(created_by=request.user)
    return _save_from(request, entry, SCHEDULE_FIELDS) or JsonResponse(
        _entry_json(entry), status=201
    )


@require_http_methods(["PATCH", "DELETE"])
@_manager_required
def admin_schedule_entry(request, pk):
    entry = get_object_or_404(BlippThemeSchedule, pk=pk)
    if request.method == "DELETE":
        entry.delete()
        return HttpResponse(status=204)
    return _save_from(request, entry, SCHEDULE_FIELDS) or JsonResponse(
        _entry_json(entry)
    )


@require_http_methods(["PATCH"])
@_manager_required
def admin_blipp(request, pk):
    config = get_object_or_404(BlippConfiguration, pk=pk)
    fields = {
        name: name
        for name in (
            "theme_override",
            "show_rank",
            "show_challenge",
            "message",
            "message_until",
        )
    }
    # An older blipp may be incomplete in ways this page cannot fix.
    untouched = {f.name for f in config._meta.fields} - set(fields)
    return _save_from(request, config, fields, untouched) or JsonResponse(
        _blipp_json(config)
    )


@require_http_methods(["POST"])
@_manager_required
def admin_blipp_reload(request, pk):
    """Ask the blipp to reload its page. It does so the next time it is idle."""
    config = get_object_or_404(BlippConfiguration, pk=pk)
    BlippConfiguration.objects.filter(pk=config.pk).update(
        reload_count=F("reload_count") + 1
    )
    return HttpResponse(status=204)


# Photos from an iPhone are in the same kind of file as its sounds
AUDIO_BRANDS = (b"M4A ", b"M4B ", b"mp41", b"mp42", b"isom", b"iso2", b"dash")


def _extension(content):
    """The file type going by the content, since the name can say anything."""
    head = content[:1024]
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return "webp"
    if head.startswith(b"RIFF") and head[8:12] == b"WAVE":
        return "wav"
    if head.startswith(b"OggS"):
        return "ogg"
    if head[4:8] == b"ftyp" and head[8:12] in AUDIO_BRANDS:
        return "m4a"
    if head.startswith(b"ID3") or (
        len(head) > 1 and head[0] == 0xFF and head[1] & 0xE6 == 0xE2
    ):
        return "mp3"
    # Not SVG, which can change by itself, hang the blipp and hold scripts. The
    # admin page makes a WebP of it.
    return None


def _image_problem(content):
    """Why the blipp should not have to show an image, or None if it can."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", Image.DecompressionBombWarning)
            image = Image.open(
                io.BytesIO(content), formats=("PNG", "JPEG", "GIF", "WEBP")
            )
        width, height = image.size
        if max(width, height) > MAX_IMAGE_SIDE:
            return f"Bilden är större än {MAX_IMAGE_SIDE} × {MAX_IMAGE_SIDE} pixlar"
        frames = getattr(image, "n_frames", 1)
    except Image.DecompressionBombError:
        return f"Bilden är större än {MAX_IMAGE_SIDE} × {MAX_IMAGE_SIDE} pixlar"
    except Exception:
        # Pillow raises all sorts of things for broken files.
        return "Bilden är trasig"
    if frames > 1 and (
        frames > MAX_FRAMES or frames * width * height > MAX_ANIMATION_PIXELS
    ):
        return "Animationen är för lång eller för stor"
    return None


def _uploads_required(view):
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if not github.is_configured():
            return _error(503, "Uppladdning av teman är inte påslaget i cafesys")
        try:
            return view(request, *args, **kwargs)
        except github.GithubError:
            logger.exception("Could not update the blipp theme repo")
            return _error(502, "Kunde inte spara på GitHub, försök igen")

    return wrapper


@require_http_methods(["POST"])
@_manager_required
@_uploads_required
def admin_file_upload(request):
    """Take one file. It is not published until a theme that uses it is."""
    upload = request.FILES.get("file")
    if upload is None:
        return _error(400, "Ingen fil skickades")
    if upload.size > MAX_FILE_SIZE:
        return _error(400, "Filen är större än 5 MB")
    content = upload.read()
    extension = _extension(content)
    if extension is None:
        return _error(400, "Filtypen stöds inte")
    problem = _image_problem(content) if extension in IMAGE_TYPES else None
    if problem:
        return _error(400, problem)

    name = f"{hashlib.sha256(content).hexdigest()[:40]}.{extension}"
    # GitHub throws away what is not committed after a while, so that goes again.
    if not BlippThemeFile.objects.filter(name=name, committed=True).exists():
        sha = github.create_blob(content)
        BlippThemeFile.objects.update_or_create(
            name=name, defaults={"git_sha": sha, "size": len(content)}
        )
    return JsonResponse({"name": name}, status=201)


@require_http_methods(["POST"])
@_manager_required
@_uploads_required
def admin_theme_save(request):
    """Publish a theme, or a new version of it if `replace` is set."""
    try:
        data = _body(request)
    except ValidationError as e:
        return _error(400, " ".join(e.messages))
    name, draft, files = data.get("name"), data.get("draft"), data.get("files")
    if (
        not isinstance(name, str)
        or not 0 < len(name.strip()) <= 64
        or not isinstance(draft, dict)
        or len(json.dumps(draft)) > MAX_DRAFT_SIZE
        or not isinstance(files, dict)
        or len(files) > MAX_THEME_FILES
        or not all(isinstance(n, str) for n in files.values())
    ):
        return _error(400, "Felaktigt tema")
    name = name.strip()
    try:
        blipp_draft.validate(draft, files)
    except ValidationError as e:
        return _error(400, " ".join(e.messages))

    found = list(BlippThemeFile.objects.filter(name__in=files.values()))
    if len(found) != len(set(files.values())):
        return _error(400, "Alla filer i temat är inte uppladdade")
    if sum(f.size for f in found) > MAX_THEME_SIZE:
        return _error(400, "Temat är större än 25 MB")
    if not data.get("replace") and BlippTheme.objects.filter(name=name).exists():
        return _error(409, "Det finns redan ett tema med det namnet")

    new = [f for f in found if not f.committed]
    if new:
        github.commit(f"Tema: {name}", {f.name: f.git_sha for f in new})
        BlippThemeFile.objects.filter(pk__in=[f.pk for f in new]).update(committed=True)

    with transaction.atomic():
        theme, _ = BlippTheme.objects.select_for_update().get_or_create(name=name)
        theme.pending_draft, theme.pending_files = draft, files
        theme.version += 1
        theme.failed = False
        theme.updated_by = request.user
        theme.save()
        pk, version = theme.pk, theme.version
        transaction.on_commit(lambda: publish_blipp_theme.delay(pk, version))
    return JsonResponse(_theme_json(theme), status=201)


@require_http_methods(["DELETE"])
@_manager_required
@_uploads_required
def admin_theme_delete(request, pk):
    theme = get_object_or_404(BlippTheme, pk=pk)
    if (
        BlippThemeSchedule.coming(BlippThemeSchedule.objects.filter(theme=theme.name))
        or BlippConfiguration.objects.filter(theme_override=theme.name).exists()
    ):
        return _error(
            409, "Temat används. Ta bort det från schemat och blipparna först"
        )

    used_by_others = set()
    for other in BlippTheme.objects.exclude(pk=pk):
        used_by_others |= other.file_names()
    unused = BlippThemeFile.objects.filter(name__in=theme.file_names() - used_by_others)
    committed = {f.name: None for f in unused if f.committed}
    if committed:
        github.commit(f"Ta bort tema: {theme.name}", committed)
    unused.delete()
    theme.delete()
    return HttpResponse(status=204)
