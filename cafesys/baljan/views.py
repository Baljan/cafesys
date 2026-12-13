# -*- coding: utf-8 -*-
import base64
import json
import itertools
import copy
from datetime import date, datetime, time, timedelta
from email.utils import make_msgid
from io import BytesIO
from logging import getLogger

from django.conf import settings
from django.contrib import auth, messages
from django.contrib.auth.decorators import login_required, permission_required
from django.contrib.auth.mixins import LoginRequiredMixin, PermissionRequiredMixin
from django.contrib.auth.models import Group, User
from django.core.exceptions import BadRequest
from django.core.cache import cache
from django.core.mail import EmailMultiAlternatives
from django.core.serializers import serialize
from django.core.signing import TimestampSigner, SignatureExpired, BadSignature
from django.urls import reverse
from django.db import transaction
from django.db.models import Sum, Count, IntegerField, Case, When, Value, Subquery, F, Q
from django.db.models.functions import (
    ExtractHour,
    ExtractMinute,
    ExtractIsoWeekDay,
    Cast,
)
from django.http import (
    HttpResponse,
    HttpResponseRedirect,
    JsonResponse,
    Http404,
    HttpRequest,
)
from django.shortcuts import render, redirect, get_object_or_404
from django.utils.translation import gettext as _
from django.views.generic import ListView
from django.views.generic.dates import WeekArchiveView
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST
from django import forms as django_forms
from django.template.loader import render_to_string

from django.contrib.auth.views import LoginView
from django.utils import timezone
from django.utils.http import (
    content_disposition_header,
    url_has_allowed_host_and_scheme,
)


import django_filters

from cafesys.baljan import google, phone, slack
from cafesys.baljan.gdpr import (
    AUTOMATIC_LIU_DETAILS,
    revoke_automatic_liu_details,
    revoke_policy,
    consent_to_policy,
    AUTOMATIC_FULLNAME,
    ACTION_PROFILE_SAVED,
    revoke_automatic_fullname,
)
from cafesys.baljan.models import MutedConsent, BlippConfiguration
from cafesys.baljan.pseudogroups import is_worker
from cafesys.baljan.templatetags.baljan_extras import display_name
from cafesys.baljan.models import Order, OrderGood
from cafesys.baljan.workdist.workdist_adapter import WorkdistAdapter
from . import credits as creditsmodule
from . import (
    forms,
    ical,
    models,
    pdf,
    planning,
    pseudogroups,
    search,
    stats,
    trades,
    bookkeep,
    dashboard,
)
from .forms import OrderForm
from .util import (
    adjacent_weeks,
    all_initials,
    available_for_call_duty,
    from_iso8601,
    htmlents,
    is_ajax,
    valid_username,
    week_dates,
    year_and_week,
)
import pytz

from cafesys.baljan.gdpr import get_policies

import stripe
from stripe import SignatureVerificationError

logger = getLogger(__name__)


def _plotting():
    """Lazy-import av plottbiblioteken (~95 MB) så de bara laddas i statistikvyerna."""
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import seaborn as sns
    from pandas import DataFrame

    return sns, plt, DataFrame


rfidSigner = TimestampSigner(
    salt="rfid"
)  # TODO: separate key? Maybe not neccecary, but why not.


# This is to allow logins from other hosts
class CustomAdminLoginView(LoginView):
    template_name = "admin/login.html"

    def get_success_url(self):
        next_url = self.request.GET.get("next")

        if next_url and url_has_allowed_host_and_scheme(
            url=next_url,
            allowed_hosts=settings.SOCIAL_AUTH_ALLOWED_REDIRECT_HOSTS,
            require_https=False,
        ):
            return next_url

        return super().get_success_url()


def logout(request):
    auth.logout(request)
    return HttpResponseRedirect("/")


def redirect_prepend_root(where):
    if where.startswith("/"):
        return HttpResponseRedirect(where)
    return HttpResponseRedirect("/%s" % where)


def home(request):
    today = date.today()
    # Get info about next open day for each café
    next_shifts_baljan = models.Shift.objects.filter(
        when__gte=today, location=0, enabled=True
    ).order_by("when", "span")
    next_shifts_byttan = models.Shift.objects.filter(
        when__gte=today, location=1, enabled=True
    ).order_by("when", "span")
    next_day_shifts_baljan = models.Shift.objects.filter(
        when=Subquery(next_shifts_baljan.values("when")[:1])
    )
    next_day_shifts_byttan = models.Shift.objects.filter(
        when=Subquery(next_shifts_byttan.values("when")[:1])
    )
    next_day_baljan = (
        next_day_shifts_baljan[0].when if len(next_day_shifts_baljan) else None
    )
    next_day_byttan = (
        next_day_shifts_byttan[0].when if len(next_day_shifts_byttan) else None
    )

    return render(
        request,
        "baljan/about.html",
        {
            "next_day_baljan": next_day_baljan,
            "next_day_shifts_baljan": next_day_shifts_baljan,
            "next_day_byttan": next_day_byttan,
            "next_day_shifts_byttan": next_day_shifts_byttan,
        },
    )


class CafeWeekView(WeekArchiveView):
    queryset = models.Shift.objects.all()
    date_field = "when"
    year_format = "%G"
    week_format = "%V"
    allow_empty = True
    allow_future = True
    location = 0

    def get_year(self):
        try:
            return self.kwargs["year"]
        except KeyError:
            return date.today().isocalendar()[0]

    def get_week(self):
        try:
            return self.kwargs["week"]
        except KeyError:
            return date.today().isocalendar()[1]

    def get_queryset(self):
        return models.Shift.objects.filter(
            location=self.location, enabled=True
        ).order_by("when")


cafe_baljan = CafeWeekView.as_view(template_name="baljan/cafe_baljan.html", location=0)
cafe_byttan = CafeWeekView.as_view(template_name="baljan/cafe_byttan.html", location=1)


#: The top level of the order form: form field, label, and the sub-type tuples
#: that belong under it. Used both when an order is placed and when the board
#: edits one, so the two always agree on what a stored item looks like.
CATERING_ITEM_GROUPS = (
    ("numberOfCoffee", "kaffe", None),
    ("numberOfTea", "te", None),
    ("numberOfSoda", "läsk/vatten", None),
    ("numberOfKlagg", "klägg", None),
    ("numberOfJochen", "Jochen", "JOCHEN_TYPES"),
    ("numberOfMinijochen", "Mini Jochen", "MINI_JOCHEN_TYPES"),
    ("numberOfPastasalad", "pastasallad", "PASTA_SALAD_TYPES"),
)


def _catering_items(form):
    """Build the stored snapshot of ordered goods from a validated OrderForm.

    Each entry keeps the form field it came from, so the snapshot can be loaded
    back into the form when the board edits the order.
    """
    items = []
    for field, label, sub_types_attr in CATERING_ITEM_GROUPS:
        items.append(
            {
                "field": field,
                "label": label,
                "count": form.cleaned_data.get(field) or 0,
                "group": None,
            }
        )
        sub_types = getattr(form, sub_types_attr, ()) if sub_types_attr else ()
        for sub_field, sub_label in sub_types:
            form_field = "numberOf%s" % sub_field.title()
            items.append(
                {
                    "field": form_field,
                    "label": sub_label,
                    "count": form.cleaned_data.get(form_field) or 0,
                    "group": label,
                }
            )
    return items


def _apply_order_form(order, form):
    """Copy a validated OrderForm onto a CateringOrder and save it."""
    data = form.cleaned_data
    order.orderer = data["orderer"]
    order.orderer_email = data["ordererEmail"]
    order.orderer_phone = data["phoneNumber"]
    order.association = data["association"]
    order.org_number = data.get("org") or ""
    order.pickup_name = data.get("pickupName") or ""
    order.pickup_email = data.get("pickupEmail") or ""
    order.pickup_phone = data.get("pickupNumber") or ""
    order.date = data["date"]
    order.pickup = int(data["pickup"])
    order.other = data.get("other") or ""
    order.allergies = data.get("allergies") or ""
    order.displayed_sum = data.get("orderSum") or ""
    order.items = _catering_items(form)
    order.save()
    # Edits move the event when the order already has one, and do nothing
    # otherwise.
    order.sync_calendar()
    return order


def _order_form_initial(order):
    """Turn a stored CateringOrder back into OrderForm initial data."""
    initial = {
        "orderer": order.orderer,
        "ordererEmail": order.orderer_email,
        "phoneNumber": order.orderer_phone,
        "association": order.association,
        "org": order.org_number,
        "pickupName": order.pickup_name,
        "pickupEmail": order.pickup_email,
        "pickupNumber": order.pickup_phone,
        "date": order.date,
        "pickup": str(order.pickup),
        "other": order.other,
        "allergies": order.allergies,
        "orderSum": order.displayed_sum,
    }
    for item in order.items:
        if item.get("count"):
            initial[item["field"]] = item["count"]
    return initial


def orderFromUs(request):
    if request.method == "POST":
        form = OrderForm(request.POST)

        if form.is_valid():
            orderer = form.cleaned_data["orderer"]
            ordererEmail = form.cleaned_data["ordererEmail"]
            association = form.cleaned_data["association"]
            # org = form.cleaned_data["org"]  # FIXME: Can this be removed?
            numberOfCoffee = form.cleaned_data["numberOfCoffee"]
            numberOfTea = form.cleaned_data["numberOfTea"]
            numberOfSoda = form.cleaned_data["numberOfSoda"]
            numberOfKlagg = form.cleaned_data["numberOfKlagg"]
            numberOfJochen = form.cleaned_data["numberOfJochen"]
            numberOfMinijochen = form.cleaned_data["numberOfMinijochen"]
            numberOfPastasalad = form.cleaned_data["numberOfPastasalad"]
            date = form.cleaned_data["date"]

            def extend_sub_types(sub_types):
                return [
                    (
                        field_name,
                        label,
                        form.cleaned_data[f"numberOf{field_name.title()}"],
                    )
                    for field_name, label in sub_types
                ]

            order_fields = (
                ("kaffe", numberOfCoffee, None),
                ("te", numberOfTea, None),
                ("läsk/vatten", numberOfSoda, None),
                ("klägg", numberOfKlagg, None),
                ("Jochen", numberOfJochen, extend_sub_types(form.JOCHEN_TYPES)),
                (
                    "Mini Jochen",
                    numberOfMinijochen,
                    extend_sub_types(form.MINI_JOCHEN_TYPES),
                ),
                (
                    "pastasallad",
                    numberOfPastasalad,
                    extend_sub_types(form.PASTA_SALAD_TYPES),
                ),
            )

            order = _apply_order_form(models.CateringOrder(), form)

            email_subject = f"[Beställning {date.strftime('%Y-%m-%d')} | {orderer} - {association} | #{order.pk}]"
            calendar_subject = (
                f"[Beställning {date.strftime('%Y-%m-%d')} | {orderer} - {association}]"
            )
            from_email = f"Baljan <{settings.DEFAULT_FROM_EMAIL}>"
            to = settings.CATERING_EMAIL

            html_content = render_to_string(
                "baljan/email/order.html",
                {
                    "data": form.cleaned_data,
                    "order_fields": order_fields,
                    # The row is already saved, so the board can be handed the
                    # link to it instead of having to look the order up.
                    "order": order,
                },
            )

            # The id is generated here rather than left to Django, which makes
            # one up inside send() and throws it away. Without it on hand there
            # is nothing for the decision mail to answer.
            message_id = make_msgid(domain="baljan.org")

            msg = EmailMultiAlternatives(
                email_subject,
                "",
                from_email,
                [to],
                headers={"Reply-To": ordererEmail, "Message-ID": message_id},
            )

            msg.attach_alternative(html_content, "text/html")

            msg.attach(
                "event.ics",
                ical.for_catering_order(order, summary=calendar_subject),
                "text/calendar",
            )
            msg.send()

            # Only once it has left: a thread we could not start is not one the
            # decision should claim to answer.
            order.board_message_id = message_id
            order.board_subject = email_subject
            order.save(
                update_fields=["board_message_id", "board_subject", "updated_at"]
            )

            # After the board's mail, not before: if that one fails the visitor
            # gets an error page, and promising "we have your order" while the
            # board never heard about it is worse than staying quiet.
            order.notify_receipt()

            messages.add_message(
                request,
                messages.SUCCESS,
                "Tack för din beställning! Ni kommer få en bekräftelse när styrelsen har behandlat din beställning.",
            )
            return HttpResponseRedirect("bestallning")
    else:
        form = OrderForm()

    return render(
        request,
        "baljan/orderForm.html",
        {
            "tab": "catering",
            "form": form,
            "thermos_sizes": models.THERMOS_SIZES,
            "prices": models.CATERING_PRICES,
        },
    )


def gift_card_order_form(request):
    if request.method == "POST":
        form = forms.GiftCardOrderForm(request.POST)
        if form.is_valid():
            data = form.cleaned_data
            order = models.GiftCardOrder.objects.create(
                orderer=data["orderer"],
                orderer_email=data["ordererEmail"],
                orderer_phone=data["phoneNumber"],
                association=data["association"],
                org_number=data["org"],
                count=data["count"],
                date=data["date"],
                other=data.get("other") or "",
            )

            msg = EmailMultiAlternatives(
                f"[Presentkort {order.date:%Y-%m-%d} | {order.orderer} - "
                f"{order.association} | #{order.pk}]",
                "",
                f"Baljan <{settings.DEFAULT_FROM_EMAIL}>",
                [settings.CATERING_EMAIL],
                reply_to=[order.orderer_email],
            )
            msg.attach_alternative(
                render_to_string("baljan/email/gift_card_order.html", {"order": order}),
                "text/html",
            )
            msg.send()
            # After the board's mail, as for catering orders.
            order.notify_receipt()

            messages.add_message(
                request,
                messages.SUCCESS,
                "Tack för din beställning av presentkort! Ni får besked när "
                "styrelsen har behandlat den.",
            )
            return HttpResponseRedirect(reverse("gift_card_order_form"))
    else:
        form = forms.GiftCardOrderForm()

    return render(
        request,
        "baljan/orderForm.html",
        {
            "tab": "presentkort",
            "gift_form": form,
            "gift_card_price": models.GIFT_CARD_PRICE,
            "gift_card_print_cost": models.GIFT_CARD_PRINT_COST,
            "gift_card_valid_weeks": models.GIFT_CARD_VALID_DAYS // 7,
            "gift_card_lead_weeks": models.GIFT_CARD_LEAD_DAYS // 7,
        },
    )


@login_required
def staff_homepage(request):
    today = date.today()
    upcoming_shifts = models.ShiftSignup.objects.filter(
        user=request.user, shift__when__gte=today
    ).order_by("shift__when", "shift__span")
    upcoming_callduty = models.OnCallDuty.objects.filter(
        user=request.user, shift__when__gte=today
    ).order_by("shift__when", "shift__span")

    tpl = {}
    tpl["upcoming_shifts"] = upcoming_shifts
    tpl["upcoming_callduty"] = upcoming_callduty

    return render(request, "baljan/staff_homepage.html", tpl)


@login_required
def semester(request, name=None, loc=0):
    selectable_semesters = models.Semester.objects.visible_to_user(
        request.user
    ).order_by("-start")

    if name is None:
        sem = models.Semester.objects.visible_to_user(request.user).current()
        if sem is None:
            sem = selectable_semesters[0] if len(selectable_semesters) else None
    else:
        sem = get_object_or_404(
            models.Semester.objects.visible_to_user(request.user), name__exact=name
        )

    tpl = {}
    tpl["semesters"] = selectable_semesters
    tpl["selected_semester"] = sem
    tpl["locations"] = models.Located.LOCATION_CHOICES
    tpl["selected_location"] = loc
    if sem:
        tpl["shifts"] = (
            models.Shift.objects.order_by("when", "span")
            .filter(semester_id=sem.id, enabled=True, location=loc)
            .prefetch_related("oncallduty_set__user")
            .prefetch_related("shiftsignup_set__user")
        )

    return render(request, "baljan/work_planning.html", tpl)


@permission_required("baljan.delete_shiftsignup")
def delete_signup(request, pk, redir):
    models.ShiftSignup.objects.get(pk=int(pk)).delete()
    return redirect_prepend_root(redir)


@permission_required("baljan.delete_oncallduty")
def delete_callduty(request, pk, redir):
    models.OnCallDuty.objects.get(pk=int(pk)).delete()
    return redirect_prepend_root(redir)


@require_POST
@permission_required("baljan.self_and_friend_signup")
def toggle_tradable(request, pk, redir):
    su = models.ShiftSignup.objects.get(pk=int(pk))
    assert (
        su.user == request.user
    )  # or request.user.has_perm('baljan.change_shiftsignup')
    su.tradable = not su.tradable
    su.save()
    return redirect_prepend_root(redir)


@login_required
def day_shifts(request, day):
    try:
        day = from_iso8601(day)
    except ValueError:
        raise Http404("Datumet existerar inte")

    tpl = {}
    tpl["semester"] = models.Semester.objects.visible_to_user(request.user).for_date(
        day
    )
    tpl["day"] = day
    tpl["shifts"] = models.Shift.objects.filter(when=day, enabled=True).order_by(
        "location", "span"
    )
    tpl["available_for_call_duty"] = avail_call_duty = available_for_call_duty()

    if request.method == "POST":
        assert request.user.is_authenticated and request.user.has_perm(
            "baljan.add_oncallduty"
        )
        span = int(request.POST["span"])
        assert span in (0, 1, 2)
        location = int(request.POST["location"])
        assert location in (loc[0] for loc in models.Located.LOCATION_CHOICES)
        shift = models.Shift.objects.get(when__exact=day, span=span, location=location)
        assert shift.enabled

        uid = int(request.POST["user"])
        signup_user = User.objects.get(pk__exact=uid)

        assert signup_user not in [
            callduty.user for callduty in shift.oncallduty_set.all()
        ]
        assert signup_user in avail_call_duty
        signup = models.OnCallDuty(user=signup_user, shift=shift)
        signup.save()

    return render(request, "baljan/day.html", tpl)


def _su_or_oc_for(s):
    # Fetch and group shift signups.
    grouped_signups = []
    col = "shift__when"
    filtfmt = col + "__%s"
    today = date.today()
    for shgroup, shclass, shfilt, falling in (
        (_("upcoming"), ("upcoming",), {filtfmt % "gte": today}, False),
        (_("past"), ("past",), {filtfmt % "lt": today}, True),
    ):
        if falling:
            order = "-" + col
            pref = "↓ "
        else:
            order = col
            pref = "↑ "

        in_group = s.filter(**shfilt).order_by(order, "shift__span")
        if in_group.count():
            grouped_signups += [(pref + shgroup, shclass, in_group)]
    return grouped_signups


def signups_for(user):
    return _su_or_oc_for(user.shiftsignup_set)


def callduties_for(user):
    return _su_or_oc_for(user.oncallduty_set)


@login_required
def profile(request):
    u = request.user
    return see_user(request, who=u.id)


@login_required
def credits(request, code=None):
    user = request.user
    tpl = {}
    refill_form = forms.RefillForm(code=code)

    if request.method == "POST":
        refill_form = forms.RefillForm(request.POST)
        if refill_form.is_valid():
            entered_code = refill_form.cleaned_data["code"]
            try:
                creditsmodule.manual_refill(entered_code, user)
                tpl["used_card"] = True
            except Exception:  # Exception is either PermissionDenied or BadRequest
                tpl["invalid_card"] = True

    tpl["refill_form"] = refill_form
    tpl["currently_available"] = user.profile.balcur()

    phys_qs = models.BalanceCode.objects.filter(used_by=user).annotate(
        date=Cast("used_at", output_field=models.models.DateTimeField()),
        type=Value("physical", output_field=models.models.CharField()),
    )

    dig_qs = models.Purchase.objects.filter(user=user).annotate(
        date=Cast("made", output_field=models.models.DateTimeField()),
        type=Value("digital", output_field=models.models.CharField()),
    )

    tpl["used_cards"] = sorted(
        itertools.chain(phys_qs, dig_qs), key=lambda obj: obj.date, reverse=True
    )

    tpl["products"] = models.Product.objects.filter(active=True).order_by("price").all()

    return render(request, "baljan/credits.html", tpl)


class OrderListView(LoginRequiredMixin, ListView):
    model = models.Order
    context_object_name = "orders"
    template_name = "baljan/orders.html"
    paginate_by = 50
    paginate_orphans = 10

    def get_queryset(self):
        user = self.request.user
        return super().get_queryset().filter(user_id=user.id).order_by("-put_at")


#: The board's four views on the same table. Slugs, not indices, so a
#: bookmarked link keeps meaning what it meant.
CATERING_TAB_TODO = "att-behandla"
CATERING_TAB_WEEK = "denna-vecka"
CATERING_TAB_UPCOMING = "kommande"
CATERING_TAB_HISTORY = "historik"

CATERING_TABS = (
    (CATERING_TAB_TODO, "Att behandla"),
    (CATERING_TAB_WEEK, "Denna vecka"),
    (CATERING_TAB_UPCOMING, "Kommande"),
    (CATERING_TAB_HISTORY, "Historik"),
)
DEFAULT_CATERING_TAB = CATERING_TAB_TODO

#: Statuses with nothing left to do. They drop straight to Historik whatever
#: their date says, because nobody is going to make them.
CATERING_DEAD_STATUSES = (
    models.CateringOrder.Status.DENIED,
    models.CateringOrder.Status.CANCELLED,
)

#: "Denna vecka" is the next seven days rather than the calendar week, which
#: would shrink to a single day every Sunday.
CATERING_WEEK_DAYS = 7

#: How many undecided orders the overview shows before linking to the tab.
CATERING_NEW_SHOWN = 5


def catering_today_orders(today):
    """Orders picked up today that are still going ahead."""
    return (
        models.CateringOrder.objects.filter(date=today)
        .exclude(status__in=CATERING_DEAD_STATUSES)
        .select_related("handout")
        .order_by("pickup", "made")
    )


CATERING_TAB_ORDERING = {
    # Ascending, so an order whose date has already passed and which nobody
    # ever answered sits at the very top where it belongs.
    CATERING_TAB_TODO: ("date", "pickup", "made"),
    CATERING_TAB_WEEK: ("date", "pickup"),
    CATERING_TAB_UPCOMING: ("date", "pickup"),
    CATERING_TAB_HISTORY: ("-date", "-pickup", "-made"),
}


def catering_tab_predicates(today):
    """One Q per tab, all built from the same reference date.

    The tabs deliberately overlap: an undecided order due on Thursday belongs
    in both "Att behandla" and "Denna vecka", so the four counts do not sum to
    the total. The first tab is a worklist, the other three are a schedule.
    """
    week_end = today + timedelta(days=CATERING_WEEK_DAYS)
    dead = Q(status__in=CATERING_DEAD_STATUSES)
    return {
        # No date window: an undecided order is work whenever it is due.
        CATERING_TAB_TODO: Q(status=models.CateringOrder.Status.PENDING),
        CATERING_TAB_WEEK: Q(date__gte=today, date__lt=week_end) & ~dead,
        CATERING_TAB_UPCOMING: Q(date__gte=week_end) & ~dead,
        CATERING_TAB_HISTORY: Q(date__lt=today) | dead,
    }


def catering_tab_counts(today):
    """How many orders each tab holds, in a single query.

    Counted on the whole table and not on the filtered queryset: a badge that
    moves as you type in the search box stops being a measure of the workload.
    """
    predicates = catering_tab_predicates(today)
    return models.CateringOrder.objects.aggregate(
        **{
            _catering_count_key(tab): Count("pk", filter=predicate)
            for tab, predicate in predicates.items()
        }
    )


def _catering_count_key(tab):
    """Slugs carry hyphens; aggregate keyword arguments cannot."""
    return tab.replace("-", "_")


class CateringOrderFilter(django_filters.FilterSet):
    """The board's filters.

    django-filter renders bare widgets with no classes at all, which leaves the
    select at its intrinsic width beside its label while the text inputs stretch
    edge to edge and run together. The widgets are spelled out here so they get
    the same Bootstrap classes as the rest of the staff pages.
    """

    status = django_filters.ChoiceFilter(
        choices=models.CateringOrder.Status.choices,
        label="Status",
        empty_label="Alla",
        widget=django_forms.Select(attrs={"class": "form-select"}),
    )
    date__gte = django_filters.DateFilter(
        field_name="date",
        lookup_expr="gte",
        label="Från och med",
        # type=date gives the native picker, as on the public order form.
        widget=django_forms.DateInput(
            attrs={"class": "form-control", "type": "date"}, format="%Y-%m-%d"
        ),
    )
    date__lte = django_filters.DateFilter(
        field_name="date",
        lookup_expr="lte",
        label="Till och med",
        widget=django_forms.DateInput(
            attrs={"class": "form-control", "type": "date"}, format="%Y-%m-%d"
        ),
    )
    association = django_filters.CharFilter(
        lookup_expr="icontains",
        label="Förening",
        widget=django_forms.TextInput(
            attrs={"class": "form-control", "placeholder": "Sök förening"}
        ),
    )

    class Meta:
        model = models.CateringOrder
        fields = []


class CateringOrderListView(PermissionRequiredMixin, ListView):
    """The board's overview of incoming orders."""

    model = models.CateringOrder
    permission_required = "baljan.manage_catering_orders"
    context_object_name = "orders"
    template_name = "baljan/catering_orders.html"
    paginate_by = 50
    paginate_orphans = 10

    def get_queryset(self):
        self.tab = self.request.GET.get("tab") or DEFAULT_CATERING_TAB
        if self.tab not in dict(CATERING_TABS):
            # A stale bookmark should land somewhere useful, not on a 404.
            self.tab = DEFAULT_CATERING_TAB
        self.today = timezone.localdate()

        queryset = (
            super()
            .get_queryset()
            # The list names who handled each order, and pre-migration rows
            # answer that from the account rather than the stored name.
            .select_related("handled_by")
            .filter(catering_tab_predicates(self.today)[self.tab])
            .order_by(*CATERING_TAB_ORDERING[self.tab])
        )
        self.filterset = CateringOrderFilter(self.request.GET, queryset=queryset)
        return self.filterset.qs

    def get_context_data(self, **kwargs):
        tpl = super().get_context_data(**kwargs)
        tpl["filter"] = self.filterset
        tpl["tab"] = self.tab
        counts = catering_tab_counts(self.today)
        tpl["tabs"] = [
            {
                "key": key,
                "label": label,
                "count": counts[_catering_count_key(key)],
                "active": key == self.tab,
            }
            for key, label in CATERING_TABS
        ]
        tpl["pending_count"] = counts[_catering_count_key(CATERING_TAB_TODO)]
        tpl["today"] = self.today
        tpl["today_orders"] = catering_today_orders(self.today)
        tpl["to_return"] = catering_orders_to_return()
        tpl["extra_order_reminder"] = extra_order_reminder()
        tpl["new_orders"] = models.CateringOrder.objects.filter(
            status=models.CateringOrder.Status.PENDING
        ).order_by("-made")[:CATERING_NEW_SHOWN]
        tpl["gift_card_pending"] = models.GiftCardOrder.objects.filter(
            status=models.GiftCardOrder.Status.PENDING
        ).count()
        return tpl


def _catering_redirect(request, order):
    """Back to `next` when it is ours, else to the order."""
    target = request.POST.get("next", "")
    if url_has_allowed_host_and_scheme(target, allowed_hosts={request.get_host()}):
        return HttpResponseRedirect(target)
    return HttpResponseRedirect(order.get_absolute_url())


def _minutes_left(delta):
    return -(-int(delta.total_seconds()) // 60)


@permission_required("baljan.manage_catering_orders")
def catering_order(request, pk):
    """Show one order, let the board edit it, and decide on it."""
    order = get_object_or_404(models.CateringOrder, pk=pk)
    form = forms.OrderForm(initial=_order_form_initial(order))
    # Unbound, and never given an `initial`: the name must be typed afresh
    # every time, because the account it would be prefilled from is shared.
    decision_form = forms.CateringDecisionForm()
    status_form = forms.CateringStatusForm()

    if request.method == "POST":
        task = request.POST.get("task", "")

        if task == "save":
            form = forms.OrderForm(
                request.POST, enforce_lead_time=False, allergy_rows=False
            )
            if form.is_valid():
                _apply_order_form(order, form)
                messages.add_message(
                    request, messages.SUCCESS, "Beställningen uppdaterades."
                )
                if order.status == models.CateringOrder.Status.APPROVED:
                    messages.add_message(
                        request,
                        messages.WARNING,
                        "Beställaren har inte fått veta om ändringen. "
                        "Skicka ett nytt besked om de behöver veta.",
                    )
                return HttpResponseRedirect(order.get_absolute_url())
            messages.add_message(
                request,
                messages.ERROR,
                "Beställningen kunde inte sparas. Se felen nedan.",
            )

        elif task == "note":
            order.staff_note = request.POST.get("staff_note", "")
            order.save()
            messages.add_message(request, messages.SUCCESS, "Anteckningen sparades.")
            return HttpResponseRedirect(order.get_absolute_url())

        elif task in ("approve", "deny"):
            message = request.POST.get("staff_message", "")
            decision_form = forms.CateringDecisionForm(request.POST)
            if decision_form.is_valid():
                name = decision_form.cleaned_data["handled_by_name"]
                # Locked so two people deciding at once cannot both mail.
                with transaction.atomic():
                    order = models.CateringOrder.objects.select_for_update().get(
                        pk=order.pk
                    )
                    cooldown = order.decision_cooldown_left()
                    if not order.can_decide:
                        error = (
                            "Beställningen är %s och kan inte få ett nytt besked."
                            % (order.get_status_display().lower())
                        )
                    elif cooldown:
                        error = (
                            "Ett besked skickades nyss. Vänta %s min innan du "
                            "skickar ett nytt." % _minutes_left(cooldown)
                        )
                    else:
                        error = None
                        if task == "approve":
                            order.approve(
                                user=request.user, handled_by_name=name, message=message
                            )
                            text = "Beställningen godkändes. Beställaren får ett mail."
                        else:
                            order.deny(
                                user=request.user, handled_by_name=name, message=message
                            )
                            text = "Beställningen nekades. Beställaren får ett mail."
                if error is None:
                    messages.add_message(request, messages.SUCCESS, text)
                    return HttpResponseRedirect(order.get_absolute_url())
                messages.add_message(request, messages.ERROR, error)
            else:
                messages.add_message(
                    request,
                    messages.ERROR,
                    "Skriv ditt namn innan du godkänner eller nekar.",
                )
            # Nothing decided and no mail sent. The typed message is put back
            # on the instance, unsaved, so the page renders it again instead
            # of making the board write it a second time.
            order.staff_message = message

        elif task == "status":
            status = request.POST.get("status", "")
            valid = {choice for choice, _label in models.CateringOrder.Status.choices}
            # Checked before the name: an unknown status is a tampered
            # request, a missing name is an ordinary mistake.
            if status not in valid:
                raise BadRequest("unknown status")
            status_form = forms.CateringStatusForm(request.POST)
            if status_form.is_valid():
                with transaction.atomic():
                    order = models.CateringOrder.objects.select_for_update().get(
                        pk=order.pk
                    )
                    # A stale page, not tampering: someone else got there first.
                    allowed = status in order.allowed_statuses()
                    if allowed:
                        # Only the approve/deny step mails the orderer; the
                        # later bookkeeping states are internal.
                        order.set_status(
                            status,
                            user=request.user,
                            handled_by_name=status_form.cleaned_data["handled_by_name"],
                        )
                if allowed:
                    messages.add_message(
                        request, messages.SUCCESS, "Statusen uppdaterades."
                    )
                    return _catering_redirect(request, order)
                messages.add_message(
                    request,
                    messages.ERROR,
                    "Beställningen är %s och kan inte bli %s."
                    % (
                        order.get_status_display().lower(),
                        models.CateringOrder.Status(status).label.lower(),
                    ),
                )
            else:
                messages.add_message(
                    request,
                    messages.ERROR,
                    "Skriv ditt namn innan du ändrar statusen.",
                )

        else:
            raise BadRequest("unknown task")

    cooldown = order.decision_cooldown_left()
    return render(
        request,
        "baljan/catering_order.html",
        {
            "order": order,
            "form": form,
            "decision_form": decision_form,
            "status_form": status_form,
            "statuses": [
                (s, models.CateringOrder.Status(s).label)
                for s in order.allowed_statuses()
            ],
            "cooldown_minutes": _minutes_left(cooldown) if cooldown else None,
        },
    )


@permission_required("baljan.manage_catering_orders")
def catering_today(request):
    """Today's pickups for the person on jour, one section per pickup window."""
    today = timezone.localdate()
    orders = catering_today_orders(today)
    pending = [o for o in orders if o.is_pending]
    windows = [
        {
            "label": label,
            "orders": [o for o in orders if o.pickup == key and not o.is_pending],
        }
        for key, label in models.CateringOrder.PICKUP_CHOICES
    ]
    return render(
        request,
        "baljan/catering_today.html",
        {
            "today": today,
            "windows": windows,
            "pending": pending,
            "has_orders": any(w["orders"] for w in windows),
            "to_return": catering_orders_to_return(),
        },
    )


def catering_orders_to_return():
    """Handed-out orders waiting for thermoses and jochen boxes to come back."""
    return (
        models.CateringOrder.objects.filter(
            status=models.CateringOrder.Status.DELIVERED
        )
        .select_related("handout")
        .order_by("date", "pickup")
    )


def _mark_returned_if_done(order, handout, user, name):
    """Move a delivered order on once nothing lent is still out."""
    if order.status == models.CateringOrder.Status.DELIVERED and handout.is_returned:
        order.set_status(
            models.CateringOrder.Status.RETURNED, user=user, handled_by_name=name
        )


def _handout_initial(order):
    """A new invoice basis, filled in from what was ordered."""
    lines = [
        {"label": label, "count": order.item_count(field), "unit_price": price}
        for field, label, price in models.CATERING_PRODUCTS
    ]
    thermoses = [
        {
            "size": "large" if size >= models.LARGE_THERMOS_CUPS else "small",
            "name": "",
        }
        for plan in order.thermos_plan()
        for size, count in plan["thermoses"]
        for _ in range(count)
    ]
    handout = models.CateringHandout(
        order=order,
        picked_up_by=order.pickup_name or order.orderer,
        picked_up_phone=order.pickup_phone or order.orderer_phone,
        return_by=order.return_by,
        # Blank rather than 0, so a forgotten count is caught, not recorded.
        jochen_boxes_out=None,
    )
    return handout, lines, thermoses


def _formset_rows(formset, keep):
    """Cleaned rows of a valid formset, skipping blanks and rows `keep` drops."""
    return [row for row in formset.cleaned_data if row and keep(row)]


def _can_hand_out(order):
    return order.status in (
        models.CateringOrder.Status.APPROVED,
        models.CateringOrder.Status.DELIVERED,
    )


def _refuse_handout(request, order):
    messages.add_message(
        request,
        messages.ERROR,
        "Beställningen är %s och kan inte lämnas ut."
        % order.get_status_display().lower(),
    )
    return HttpResponseRedirect(order.get_absolute_url())


@permission_required("baljan.manage_catering_orders")
def catering_handout(request, pk):
    """Write the invoice basis and hand the order out."""
    order = get_object_or_404(models.CateringOrder, pk=pk)
    if not _can_hand_out(order):
        return _refuse_handout(request, order)

    handout = getattr(order, "handout", None)
    if handout is None:
        handout, lines, thermoses = _handout_initial(order)
    else:
        lines, thermoses = handout.lines, handout.thermoses

    data = request.POST if request.method == "POST" else None
    form = forms.CateringHandoutForm(
        data, instance=handout, boxes_required=bool(order.extra_order_items())
    )
    line_formset = forms.CateringLineFormSet(data, initial=lines, prefix="lines")
    thermos_formset = forms.CateringThermosFormSet(
        data, initial=thermoses, prefix="thermoses"
    )

    if data is not None:
        if form.is_valid() and line_formset.is_valid() and thermos_formset.is_valid():
            with transaction.atomic():
                order = models.CateringOrder.objects.select_for_update().get(pk=pk)
                if not _can_hand_out(order):
                    return _refuse_handout(request, order)
                # Two people on the same order: the second must not insert a
                # second basis and trip the unique constraint.
                if handout.pk is None and hasattr(order, "handout"):
                    messages.add_message(
                        request,
                        messages.ERROR,
                        "Någon annan fyllde nyss i underlaget. Kontrollera det här.",
                    )
                    return HttpResponseRedirect(request.path)
                handout = form.save(commit=False)
                handout.order = order
                handout.lines = _formset_rows(line_formset, lambda r: r["count"])
                handout.thermoses = _formset_rows(thermos_formset, lambda r: r["size"])
                handout.save()
                if order.status == models.CateringOrder.Status.APPROVED:
                    order.set_status(
                        models.CateringOrder.Status.DELIVERED,
                        user=request.user,
                        handled_by_name=handout.handed_out_by,
                    )
                # Nothing lent means nothing to wait for.
                _mark_returned_if_done(
                    order, handout, request.user, handout.handed_out_by
                )
            messages.add_message(
                request, messages.SUCCESS, "Fakturaunderlaget sparades."
            )
            return _catering_redirect(request, order)
        messages.add_message(
            request, messages.ERROR, "Underlaget kunde inte sparas. Se felen nedan."
        )

    return render(
        request,
        "baljan/catering_handout.html",
        {
            "order": order,
            "form": form,
            "line_formset": line_formset,
            "thermos_formset": thermos_formset,
            "next": request.GET.get("next") or request.POST.get("next", ""),
        },
    )


@permission_required("baljan.manage_catering_orders")
def catering_return(request, pk):
    """Record thermoses and jochen boxes coming back."""
    handout = get_object_or_404(
        models.CateringHandout.objects.select_related("order"), order__pk=pk
    )
    data = request.POST if request.method == "POST" else None
    form = forms.CateringReturnForm(
        data, instance=handout, boxes_required=bool(handout.jochen_boxes_out)
    )
    thermos_formset = forms.CateringThermosReturnFormSet(
        data, initial=handout.thermoses, prefix="thermoses"
    )

    if data is not None:
        if form.is_valid() and thermos_formset.is_valid():
            with transaction.atomic():
                order = models.CateringOrder.objects.select_for_update().get(pk=pk)
                handout = form.save(commit=False)
                handout.thermoses = _formset_rows(thermos_formset, lambda r: r["size"])
                handout.save()
                _mark_returned_if_done(
                    order, handout, request.user, form.cleaned_data["handled_by_name"]
                )
            messages.add_message(request, messages.SUCCESS, "Återlämningen sparades.")
            return _catering_redirect(request, handout.order)
        messages.add_message(
            request, messages.ERROR, "Återlämningen kunde inte sparas. Se felen nedan."
        )

    return render(
        request,
        "baljan/catering_return.html",
        {
            "order": handout.order,
            "form": form,
            "thermos_formset": thermos_formset,
            "next": request.GET.get("next") or request.POST.get("next", ""),
        },
    )


@require_POST
@permission_required("baljan.manage_catering_orders")
def catering_return_all(request, pk):
    """Everything back in one click, from the lists of what is still out."""
    order = get_object_or_404(models.CateringOrder, pk=pk)
    form = forms.CateringStatusForm(request.POST)
    if not form.is_valid():
        messages.add_message(
            request, messages.ERROR, "Skriv ditt namn innan du registrerar."
        )
        return _catering_redirect(request, order)

    name = form.cleaned_data["handled_by_name"]
    with transaction.atomic():
        order = models.CateringOrder.objects.select_for_update().get(pk=pk)
        done = order.status == models.CateringOrder.Status.DELIVERED
        if done:
            handout = getattr(order, "handout", None)
            if handout is not None:
                handout.return_everything(name, timezone.localdate())
            order.set_status(
                models.CateringOrder.Status.RETURNED,
                user=request.user,
                handled_by_name=name,
            )
    if done:
        messages.add_message(
            request,
            messages.SUCCESS,
            "Beställning #%s från %s är återlämnad." % (order.pk, order.association),
        )
    else:
        # A stale page: someone else got there first.
        messages.add_message(
            request,
            messages.INFO,
            "Beställning #%s är redan %s."
            % (order.pk, order.get_status_display().lower()),
        )
    return _catering_redirect(request, order)


@permission_required("baljan.manage_catering_orders")
def catering_invoicing(request):
    """Handed-out orders still to invoice, for the vice chair."""
    today = timezone.localdate()
    status = models.CateringOrder.Status
    orders = (
        models.CateringOrder.objects.filter(
            Q(status__in=(status.DELIVERED, status.RETURNED))
            | Q(status=status.APPROVED, date__lt=today)
        )
        .select_related("handout")
        .order_by("date", "pickup")
    )
    return render(
        request,
        "baljan/catering_invoicing.html",
        {"orders": orders},
    )


@permission_required("baljan.manage_catering_orders")
def catering_invoice_basis(request, pk):
    """The invoice basis laid out like the paper form, for reading and printing."""
    handout = get_object_or_404(
        models.CateringHandout.objects.select_related("order"), order__pk=pk
    )
    return render(
        request,
        "baljan/catering_invoice_basis.html",
        {
            "order": handout.order,
            "handout": handout,
            "lines": handout.line_rows(),
        },
    )


def _add_extra_lines(totals, lines):
    """Sum extra-order lines into `totals`, keyed by field, children included."""
    for line in lines:
        entry = totals.setdefault(
            line["field"],
            {
                "field": line["field"],
                "label": line["label"],
                "count": 0,
                "children": {},
            },
        )
        entry["count"] += line["count"]
        for child in line["children"]:
            sub = entry["children"].setdefault(
                child["field"], {"label": child["label"], "count": 0}
            )
            sub["count"] += child["count"]


def _extra_totals_list(totals):
    return [
        {**entry, "children": list(entry["children"].values())}
        for entry in totals.values()
    ]


def _extra_order_week_start(week):
    """Monday of the week the ISO date `week` falls in, else the next one to send."""
    try:
        day = date.fromisoformat(week or "")
    except ValueError:
        return models.next_extra_order_week()
    return day - timedelta(days=day.weekday())


def _extra_order_week(start):
    """Approved and pending orders with extra goods for the week from Monday `start`."""
    end = start + timedelta(days=7)

    orders = (
        models.CateringOrder.objects.filter(date__gte=start, date__lt=end)
        .exclude(status__in=CATERING_DEAD_STATUSES)
        .order_by("date", "pickup", "made")
    )
    approved = []
    pending = []
    for order in orders:
        lines = order.extra_order_lines()
        if lines:
            entry = {"order": order, "lines": lines}
            (pending if order.is_pending else approved).append(entry)
    return end, approved, pending


def extra_order_reminder(now=None):
    """The extra order due today, if it has any orders, else None."""
    start = models.next_extra_order_week(now)
    deadline = models.extra_order_deadline(start)
    passed = (now or timezone.now()) > deadline
    if deadline.date() != timezone.localdate(now) or passed:
        return None
    _end, approved, pending = _extra_order_week(start)
    if not approved and not pending:
        return None
    return {
        "start": start,
        "week": year_and_week(start)[1],
        "deadline": deadline,
        "approved": len(approved),
        "pending": len(pending),
    }


def _allergy_prefill(order):
    """What the jour starts from in the allergy box, or None if nothing to write."""
    others = [
        {"label": f"{item['group']} ({item['label']})", "count": item["count"]}
        for item in order.items
        if item.get("field") in models.EXTRA_ORDER_OTHER_FIELDS and item.get("count")
    ]
    allergies = order.allergies.strip()
    if not others and not allergies:
        return None
    return {
        "text": f"{order.association} {order.date:%d/%m}: {allergies}".strip(),
        "others": others,
    }


@permission_required("baljan.manage_catering_orders")
def catering_extra_order(request):
    """What to put in the Smörgåsfiket order for one pickup week."""
    start = _extra_order_week_start(request.GET.get("vecka"))
    end, approved, pending = _extra_order_week(start)
    deadline = models.extra_order_deadline(start)

    days = {}
    week_totals = {}
    allergies = []
    for entry in approved:
        order, lines = entry["order"], entry["lines"]
        day = days.setdefault(
            order.date, {"date": order.date, "orders": [], "totals": {}}
        )
        day["orders"].append(entry)
        _add_extra_lines(day["totals"], lines)
        _add_extra_lines(week_totals, lines)
        prefill = _allergy_prefill(order)
        if prefill:
            allergies.append({"order": order, **prefill})

    for day in days.values():
        day["totals"] = _extra_totals_list(day["totals"])

    return render(
        request,
        "baljan/catering_extra_order.html",
        {
            "start": start,
            "end": end - timedelta(days=1),
            "week": year_and_week(start)[1],
            "deadline": deadline,
            "deadline_passed": timezone.now() > deadline,
            "days": list(days.values()),
            "week_totals": _extra_totals_list(week_totals),
            "pending": pending,
            "allergies": allergies,
            "previous_week": start - timedelta(days=7),
            "next_week": end,
        },
    )


@require_POST
@permission_required("baljan.manage_catering_orders")
def catering_extra_order_pdf(request):
    """The week's extra order as the PDF mailed to Smörgåsfiket."""
    start = _extra_order_week_start(request.POST.get("vecka"))
    _end, approved, _pending = _extra_order_week(start)
    orders = [entry["order"] for entry in approved]
    allergies = {
        order.pk: request.POST.get(f"allergy_{order.pk}", "") for order in orders
    }
    week = year_and_week(start)[1]

    response = HttpResponse(content_type="application/pdf")
    response["Content-Disposition"] = content_disposition_header(
        True, f"Extrabeställning v.{week}.pdf"
    )
    pdf.extra_order_week(response, week, orders, allergies, display_name(request.user))
    return response


GIFT_CARD_TABS = (
    ("att-behandla", "Att behandla"),
    ("kommande", "Kommande"),
    ("historik", "Historik"),
)


def gift_card_tab_predicates(today):
    """Pending orders, decided ones still to hand out, and the rest."""
    Status = models.GiftCardOrder.Status
    return {
        "att-behandla": Q(status=Status.PENDING),
        "kommande": Q(status=Status.APPROVED),
        "historik": Q(status__in=(Status.DENIED, Status.CANCELLED, Status.DELIVERED)),
    }


class GiftCardOrderListView(PermissionRequiredMixin, ListView):
    model = models.GiftCardOrder
    permission_required = "baljan.manage_catering_orders"
    context_object_name = "orders"
    template_name = "baljan/gift_card_orders.html"
    paginate_by = 50

    def get_queryset(self):
        self.tab = self.request.GET.get("tab")
        if self.tab not in dict(GIFT_CARD_TABS):
            self.tab = GIFT_CARD_TABS[0][0]
        predicate = gift_card_tab_predicates(timezone.localdate())[self.tab]
        ordering = ("-date", "-made") if self.tab == "historik" else ("date", "made")
        return (
            super()
            .get_queryset()
            .select_related("handled_by")
            .filter(predicate)
            .order_by(*ordering)
        )

    def get_context_data(self, **kwargs):
        tpl = super().get_context_data(**kwargs)
        predicates = gift_card_tab_predicates(timezone.localdate())
        counts = models.GiftCardOrder.objects.aggregate(
            **{
                key.replace("-", "_"): Count("pk", filter=predicates[key])
                for key, _label in GIFT_CARD_TABS
            }
        )
        tpl["tab"] = self.tab
        tpl["tabs"] = [
            {
                "key": key,
                "label": label,
                "count": counts[key.replace("-", "_")],
                "active": key == self.tab,
            }
            for key, label in GIFT_CARD_TABS
        ]
        return tpl


@permission_required("baljan.manage_catering_orders")
def gift_card_order(request, pk):
    order = get_object_or_404(models.GiftCardOrder, pk=pk)
    decision_form = forms.CateringDecisionForm()
    status_form = forms.CateringStatusForm()

    if request.method == "POST":
        task = request.POST.get("task", "")

        if task == "note":
            order.staff_note = request.POST.get("staff_note", "")
            order.save()
            messages.add_message(request, messages.SUCCESS, "Anteckningen sparades.")
            return HttpResponseRedirect(order.get_absolute_url())

        elif task in ("approve", "deny"):
            message = request.POST.get("staff_message", "")
            decision_form = forms.CateringDecisionForm(request.POST)
            if decision_form.is_valid():
                name = decision_form.cleaned_data["handled_by_name"]
                # Locked so two people deciding at once cannot both mail.
                with transaction.atomic():
                    order = models.GiftCardOrder.objects.select_for_update().get(
                        pk=order.pk
                    )
                    cooldown = order.decision_cooldown_left()
                    if not order.can_decide:
                        error = (
                            "Beställningen är %s och kan inte få ett nytt besked."
                            % order.get_status_display().lower()
                        )
                    elif cooldown:
                        error = (
                            "Ett besked skickades nyss. Vänta %s min innan du "
                            "skickar ett nytt." % _minutes_left(cooldown)
                        )
                    else:
                        error = None
                        decide = order.approve if task == "approve" else order.deny
                        decide(user=request.user, handled_by_name=name, message=message)
                if error is None:
                    text = (
                        "Beställningen godkändes."
                        if task == "approve"
                        else "Beställningen nekades."
                    )
                    messages.add_message(
                        request, messages.SUCCESS, text + " Beställaren får ett mail."
                    )
                    return HttpResponseRedirect(order.get_absolute_url())
                messages.add_message(request, messages.ERROR, error)
            else:
                messages.add_message(
                    request,
                    messages.ERROR,
                    "Skriv ditt namn innan du godkänner eller nekar.",
                )
            order.staff_message = message

        elif task == "status":
            status = request.POST.get("status", "")
            if status not in models.GiftCardOrder.Status.values:
                raise BadRequest("unknown status")
            status_form = forms.CateringStatusForm(request.POST)
            if status_form.is_valid():
                with transaction.atomic():
                    order = models.GiftCardOrder.objects.select_for_update().get(
                        pk=order.pk
                    )
                    allowed = status in order.allowed_statuses()
                    if allowed:
                        order.set_status(
                            status,
                            user=request.user,
                            handled_by_name=status_form.cleaned_data["handled_by_name"],
                        )
                if allowed:
                    messages.add_message(
                        request, messages.SUCCESS, "Statusen uppdaterades."
                    )
                    return HttpResponseRedirect(order.get_absolute_url())
                messages.add_message(
                    request,
                    messages.ERROR,
                    "Beställningen är %s och kan inte bli %s."
                    % (
                        order.get_status_display().lower(),
                        models.GiftCardOrder.Status(status).label.lower(),
                    ),
                )
            else:
                messages.add_message(
                    request, messages.ERROR, "Skriv ditt namn innan du ändrar statusen."
                )

        else:
            raise BadRequest("unknown task")

    cooldown = order.decision_cooldown_left()
    return render(
        request,
        "baljan/gift_card_order.html",
        {
            "order": order,
            "decision_form": decision_form,
            "status_form": status_form,
            "statuses": [
                (s, models.GiftCardOrder.Status(s).label)
                for s in order.allowed_statuses()
            ],
            "cooldown_minutes": _minutes_left(cooldown) if cooldown else None,
        },
    )


def _order_by_token(token):
    return get_object_or_404(models.CateringOrder, access_token=token)


@never_cache
def catering_order_status(request, token):
    """The orderer's own view of their order, reached from the link we mailed.

    Deliberately open: the token in the URL is the credential. Nothing here is
    for the board, so `staff_note`, `handled_by` and the mail history stay out
    of the template.
    """
    order = _order_by_token(token)
    response = render(
        request,
        "baljan/catering_order_status.html",
        {"order": order, "CATERING_EMAIL": settings.CATERING_EMAIL},
    )
    # A forwarded link should not end up in a search index, and the token must
    # not ride along in the Referer when someone clicks a link on the page.
    response["X-Robots-Tag"] = "noindex, nofollow"
    response["Referrer-Policy"] = "no-referrer"
    return response


@never_cache
def catering_order_calendar(request, token):
    order = _order_by_token(token)
    response = HttpResponse(
        ical.for_catering_order(order), content_type="text/calendar"
    )
    response["Content-Disposition"] = (
        'attachment; filename="bestallning-%s.ics"' % order.pk
    )
    response["X-Robots-Tag"] = "noindex, nofollow"
    return response


@login_required
def see_user(request, who):
    u = request.user
    tpl = {}

    watched = get_object_or_404(User, id=who)
    watching_self = u == watched
    if u.is_authenticated:
        profile_form_cls_inst = (
            (forms.UserForm, u),
            (forms.ProfileForm, u.profile),
        )

    if watching_self and request.method == "POST":
        # Handle policy consent and revocation actions
        if request.POST.get("policy") is not None:
            if not is_worker(u):
                policy_name, policy_version, action = request.POST.get("policy").split(
                    "/"
                )
                if action == "revoke":
                    revoke_policy(u, policy_name)
                    return redirect(request.path)
                elif action == "consent":
                    consent_to_policy(u, policy_name, int(policy_version))
                    if (
                        policy_name == AUTOMATIC_LIU_DETAILS
                        or policy_name == AUTOMATIC_FULLNAME
                    ):
                        logout(request)
                        return redirect(
                            reverse("social:begin", args=["liu"])
                            + "?next="
                            + request.path
                        )
        else:
            profile_forms = [
                c(request.POST, request.FILES, instance=i)
                for c, i in profile_form_cls_inst
            ]

            # Make sure all forms are valid before saving.
            all_valid = True
            for f in profile_forms:
                if not f.is_valid():
                    all_valid = False
            if all_valid:
                for f in profile_forms:
                    f.save()

                MutedConsent.log(u, ACTION_PROFILE_SAVED)
            else:
                messages.add_message(
                    request,
                    messages.WARNING,
                    "Kunde inte spara din profil. Ditt LiU-kortnummer kanske finns sparat hos någon annan användare.",
                )

        return redirect(reverse("profile"))

    tpl["watched"] = watched
    tpl["watching_self"] = watching_self
    tpl["challenge_wins"] = models.CoffeeChallenge.times_completed(watched)
    tpl["challenge_title"] = models.CoffeeChallenge.TITLE
    tpl["watched_groups"] = (
        pseudogroups.real_only().filter(user=watched).order_by("name")
    )

    if watching_self:
        tpl["sent_trade_requests"] = tr_sent = trades.requests_sent_by(u)
        tpl["received_trade_requests"] = tr_recd = trades.requests_sent_to(u)
        tpl["trade_requests"] = tr_sent or tr_recd
        profile_forms = [c(instance=i) for c, i in profile_form_cls_inst]
        tpl["profile_forms"] = profile_forms

        policies = get_policies(u)
        tpl["policies"] = policies

        tpl["is_worker"] = is_worker(u)

    # Call duties come after work shifts because they are more frequent.
    tpl["signup_types"] = (
        (_("work shifts"), ["work"], signups_for(watched)),
        (_("call duties"), ["call-duty"], callduties_for(watched)),
    )
    return render(request, "baljan/user.html", tpl)


@login_required
def card_id(request, signed_rfid=None):
    # Signed rfid right now is to make sure only "the blipp" can
    # create GET urls for setting a specific rfid.
    # If we in the future want to restrict users from freely setting
    # card_ids we should verify signature in POST as well.

    user = request.user
    tpl = {}

    rfid = None
    if request.method == "GET" and signed_rfid is not None:
        try:
            # If not done within 3 mins, user should try again.
            rfid = int(rfidSigner.unsign(signed_rfid, max_age=180))
        except SignatureExpired:
            tpl["signature_error"] = (
                "Registreringslänken du använder har gått ut, påbörja registreringen på nytt."
            )
        except (BadSignature, ValueError):
            tpl["signature_error"] = (
                "Registreringslänken du använder är felaktig, påbörja registreringen på nytt."
            )

    if request.method == "POST":
        form = forms.ProfileCardIdForm(request.POST, instance=user.profile)
        if form.is_valid():
            form.save()
            MutedConsent.log(user, ACTION_PROFILE_SAVED)

    elif request.method == "GET":
        form = forms.ProfileCardIdForm(initial={"card_id": rfid})

    tpl["form"] = form
    tpl["url_rfid"] = rfid
    tpl["prev_card_id"] = user.profile.pretty_card_id()

    return render(request, "baljan/card_id.html", tpl)


@login_required
def see_group(request, group_name):
    tpl = {}
    tpl["group"] = group = get_object_or_404(Group, name__exact=group_name)
    tpl["other_groups"] = (
        pseudogroups.real_only().exclude(name__exact=group_name).order_by("name")
    )
    tpl["members"] = group.user_set.all().order_by("first_name", "last_name")
    tpl["pseudo_groups"] = pseudogroups.for_group(group)
    return render(request, "baljan/group.html", tpl)


@login_required
@csrf_exempt
def search_person(request):
    tpl = {}
    terms = ""
    hits = []
    if request.method == "POST":
        terms = request.POST["search-terms"]
        is_admin = request.user.has_perm(
            "baljan.view_profile"
        )  # Admins can search by card number.
        hits = search.for_person(terms, is_admin=is_admin)

    if is_ajax(request):
        ser = serialize(
            "json",
            hits,
            fields=(
                "first_name",
                "last_name",
                "username",
            ),
        )
        return HttpResponse(ser)

    tpl["terms"] = terms
    tpl["hits"] = hits
    tpl["groups"] = pseudogroups.real_only().order_by("name")
    return render(request, "baljan/search_person.html", tpl)


@permission_required("baljan.self_and_friend_signup")
def trade_take(request, signup_pk, redir):
    u = request.user
    tpl = {}
    signup = models.ShiftSignup.objects.get(pk=signup_pk)

    try:
        tpl["take"] = take = trades.TakeRequest(signup, u)

        if request.method == "POST":
            offers = []
            for field, value in list(request.POST.items()):
                if not field.startswith("signup_"):
                    continue
                pk = int(value)
                offers.append(models.ShiftSignup.objects.get(pk=pk))
            [take.add_offer(o) for o in offers]
            take.save()
            tpl["saved"] = True
        else:
            take.load()

        tpl["redir"] = redir

        return render(request, "baljan/trade.html", tpl)
    except trades.TakeRequest.DoubleSignup:
        messages.add_message(
            request, messages.ERROR, _("This would result in a double booking.")
        )
        return redirect_prepend_root(redir)
    except trades.TakeRequest.Error:
        messages.add_message(request, messages.ERROR, _("Invalid trade request."))
        return redirect_prepend_root(redir)


def _trade_answer(request, request_pk, redir, accept):
    u = request.user
    tr = models.TradeRequest.objects.get(pk=int(request_pk))
    assert tr in trades.requests_sent_to(u)
    if accept:
        tr.accept()
    else:
        tr.deny()
    return redirect_prepend_root(redir)


@permission_required("baljan.self_and_friend_signup")
def trade_accept(request, request_pk, redir):
    return _trade_answer(request, request_pk, redir, accept=True)


@permission_required("baljan.self_and_friend_signup")
def trade_deny(request, request_pk, redir):
    return _trade_answer(request, request_pk, redir, accept=False)


def _pair_matrix(pairs):
    col_count = 10
    row_count = len(pairs) // col_count
    if len(pairs) % col_count != 0:
        row_count += 1

    slots = [[None for c in range(col_count)] for r in range(row_count)]
    for i, pair in enumerate(pairs):
        row_idx, col_idx = i // col_count, i % col_count
        slots[row_idx][col_idx] = pair
    return slots


@permission_required("baljan.manage_job_openings")
def job_opening_projector(request, semester_name):
    # TODO: I cant figure out what this site is used for
    # or if it is even used anymore
    # Eitherway, it uses request.is_ajax() which got deprecated django 3.1
    tpl = {}
    tpl["semester"] = sem = get_object_or_404(
        models.Semester, name__exact=semester_name
    )

    pairs = sem.shiftcombination_set.order_by("label")
    slots = _pair_matrix(pairs)
    tz = pytz.timezone(settings.TIME_ZONE)
    tpl["now"] = now = datetime.now(tz).strftime("%H:%M:%S")

    if is_ajax(request):
        pair_info = []
        for pair in pairs:
            pair_info.append(
                {
                    "label": pair.label,
                    "free": pair.is_free(),
                }
            )
        return HttpResponse(json.dumps({"now": now, "pairs": pair_info}))

    tpl["slots"] = slots
    return render(request, "baljan/job_opening_projector.html", tpl)


@permission_required("baljan.manage_job_openings")
@csrf_exempt
@transaction.atomic
def job_opening(request, semester_name):
    tpl = {}
    tpl["semester"] = sem = get_object_or_404(
        models.Semester, name__exact=semester_name
    )

    found_user = None
    if request.method == "POST":
        if is_ajax(request):  # find user
            shift_ids = request.POST.getlist("shift_ids[]")
            print(request.POST, shift_ids)
            if len(shift_ids) > 0:
                shift_combs = models.ShiftSignup.objects.filter(shift_id__in=shift_ids)

                info = {}
                if len(shift_combs) == 0:
                    info["msg"] = _("Shift combination not found for semester.")
                    info["msg_class"] = "invalid"
                else:
                    users = set()
                    for comb in shift_combs:
                        users.add(comb.user)
                    info["users"] = list(
                        map(
                            lambda user: {
                                "username": user.username,
                                "text": "%s (%s)"
                                % (user.get_full_name(), user.username),
                                "phone": user.profile.mobile_phone,
                                "url": user.get_absolute_url(),
                            },
                            list(users),
                        )
                    )
                    info["msg"] = _("OK")
                    info["msg_class"] = "saved"
                    info["all_ok"] = True

                return HttpResponse(json.dumps(info))

            searched_for = request.POST.get("liu_id", "")
            valid_search = valid_username(searched_for)

            if valid_search:
                results = search.for_person(searched_for, use_cache=False)
                if len(results) == 1:
                    found_user = results[0]

            if valid_search and found_user is None:
                # FIXME: There was originally code for creating a user using information from
                #        Kårservice Kobra here but as of their shutdown the 24th of May 2018
                #        this functionality has been removed. If an alternative to Kobra
                #        emerges this functionality should be restored along with similar
                #        functionality for the blipp (see comment in views.do_blipp).
                logger.info("%s not found" % searched_for)

            info = {}
            info["user"] = None
            info["msg"] = _("enter liu id")
            info["msg_class"] = "pending"
            info["all_ok"] = False
            if found_user:
                info["user"] = {
                    "username": found_user.username,
                    "text": "%s (%s)"
                    % (found_user.get_full_name(), found_user.username),
                    "phone": found_user.profile.mobile_phone,
                    "url": found_user.get_absolute_url(),
                }
                info["msg"] = _("OK")
                info["msg_class"] = "saved"
                info["all_ok"] = True
            else:
                if valid_search:
                    info["msg"] = _("liu id unfound")
                    info["msg_class"] = "invalid"
            return HttpResponse(json.dumps(info))
        else:  # the user hit save, assign users to shifts
            shift_ids = [int(x) for x in request.POST["shift-ids"].split("|")]
            usernames = request.POST["user-ids"].split("|")
            phones = request.POST["phones"].split("|")

            # Update phone numbers.
            for uname, phone in zip(usernames, phones):
                try:
                    to_update = models.Profile.objects.get(user__username__exact=uname)
                    to_update.mobile_phone = phone
                    to_update.save()
                except Exception:  # Probably models.Profile.DoesNotExist
                    logger.error("invalid phone for %s: %r" % (uname, phone))

            # Assign to shifts.
            shifts_to_save = models.Shift.objects.filter(pk__in=shift_ids)
            users_to_save = User.objects.filter(username__in=usernames)
            for shift_to_save in shifts_to_save:
                for user_to_save in users_to_save:
                    signup, created = models.ShiftSignup.objects.get_or_create(
                        user=user_to_save, shift=shift_to_save
                    )
                    if created:
                        logger.info("%r created" % signup)
                    else:
                        logger.info("%r already existed" % signup)

    pairs = sem.shiftcombination_set.order_by("label")
    slots = _pair_matrix(pairs)

    pair_javascript = {}
    for pair in pairs:
        shifts = pair.shifts.order_by("when")
        pair_javascript[pair.label] = {
            "shifts": [str(sh.name()) for sh in shifts],
            "ids": [sh.pk for sh in shifts],
        }

    tpl["slots"] = slots
    tpl["pair_javascript"] = json.dumps(pair_javascript)
    tpl["pairs_free"] = pairs_free = len([p for p in pairs if p.is_free()])
    tpl["pairs_taken"] = pairs_taken = len([p for p in pairs if p.is_taken()])
    tpl["pairs_total"] = pairs_total = pairs_free + pairs_taken
    tpl["pairs_taken_percent"] = int(round(pairs_taken * 100.0 / pairs_total))
    return render(request, "baljan/job_opening.html", tpl)


@permission_required("baljan.delete_oncallduty")
@permission_required("baljan.add_oncallduty")
@permission_required("baljan.change_oncallduty")
@csrf_exempt
def call_duty_week(request, year=None, week=None):
    if year is None or week is None:
        year, week = year_and_week()
        plan = planning.BoardWeek.current_week()
    else:
        year = int(year)
        week = int(week)
        plan = planning.BoardWeek(year, week)

    oncall_ids = [[str(oc.id) for oc in sh] for sh in plan.oncall()]
    dom_ids = plan.dom_ids()
    real_ids = dict(list(zip(dom_ids, plan.shift_ids())))
    oncall = dict(list(zip(dom_ids, oncall_ids)))

    avails = plan.available()
    uids = [str(u.id) for u in avails]

    names = [display_name(u) for u in avails]

    initials = all_initials(avails)
    id_initials = dict(list(zip(uids, initials)))

    disp_names = ["%s (%s)" % (name, inits) for name, inits in zip(names, initials)]
    disp_names = [htmlents(dn) for dn in disp_names]
    disp_names = ["&nbsp;".join(dn.split()) for dn in disp_names]

    drag_ids = ["drag-%s" % i for i in initials]
    drags = []
    for drag_id, disp_name in zip(drag_ids, disp_names):
        drags.append('<span id="%s">%s</span>' % (drag_id, disp_name))

    id_drags = dict(list(zip(uids, drags)))

    if request.method == "POST" and is_ajax(request):
        initial_users = dict(list(zip(initials, avails)))
        all_old_users = [
            User.objects.filter(oncallduty__shift=shift).distinct()
            for shift in plan.shifts
        ]

        all_new_users = []
        for dom_id, shift in zip(dom_ids, plan.shifts):
            if dom_id in request.POST:
                all_new_users.append(
                    [initial_users[x] for x in request.POST[dom_id].split("|")]
                )
            else:
                all_new_users.append([])

        # Remove old users
        models.OnCallDuty.bulk_remove_shifts(plan.shifts, all_old_users, all_new_users)

        # add new users
        for error in models.OnCallDuty.bulk_add_shifts(
            plan.shifts, all_old_users, all_new_users
        ):
            messages.add_message(request, messages.ERROR, error, extra_tags="danger")

        messages.add_message(request, messages.SUCCESS, _("Your changes were saved."))
        return HttpResponse(json.dumps({"OK": True}))

    adjacent = adjacent_weeks(week_dates(year, week)[0])
    tpl = {}
    tpl["week"] = week
    tpl["year"] = year
    tpl["prev_y"] = adjacent[0][0]
    tpl["prev_w"] = adjacent[0][1]
    tpl["next_y"] = adjacent[1][0]
    tpl["next_w"] = adjacent[1][1]
    tpl["real_ids"] = json.dumps(real_ids)
    tpl["oncall"] = json.dumps(oncall)
    tpl["drags"] = json.dumps(id_drags)
    tpl["initials"] = json.dumps(id_initials)
    tpl["uids"] = json.dumps(uids)
    tpl["locations"] = models.Located.LOCATION_CHOICES
    tpl["weekdays"] = list(
        zip(range(1, 6), ["Måndag", "Tisdag", "Onsdag", "Torsdag", "Fredag"])
    )
    tpl["spans"] = list(range(3))
    tpl["semester"] = models.Semester.objects.for_date(week_dates(year, week)[0])
    return render(request, "baljan/call_duty_week.html", tpl)


@permission_required("baljan.delete_oncallduty")
@permission_required("baljan.add_oncallduty")
@permission_required("baljan.change_oncallduty")
def call_duty_overview(request):
    if "semester" in request.GET:
        request.session["call_duty_semester"] = request.GET["semester"]
        return redirect("call_duty_overview")

    semesters = models.Semester.objects.order_by("-start")
    sem = (
        semesters.filter(name=request.session.get("call_duty_semester")).first()
        or models.Semester.objects.current()
        or models.Semester.objects.upcoming().first()
        or semesters.first()
    )

    tpl = {
        "semesters": semesters,
        "selected_semester": sem,
        "weeks": planning.semester_weeks(sem) if sem else [],
        "board": available_for_call_duty(),
    }
    return render(request, "baljan/call_duty_overview.html", tpl)


@permission_required("baljan.delete_oncallduty")
@permission_required("baljan.add_oncallduty")
@permission_required("baljan.change_oncallduty")
@require_POST
def call_duty_update_week(request):
    def spot(prefix):
        year = int(request.POST[prefix + "year"])
        week = int(request.POST[prefix + "week"])
        if year_and_week(week_dates(year, week)[0]) != (year, week):
            raise ValueError("week")
        return (year, week, int(request.POST.get(prefix + "slot", 1)))

    try:
        action = request.POST["action"]
        if action == "set":
            target = spot("")
            user_id = request.POST.get("user")
            user = available_for_call_duty().get(pk=user_id) if user_id else None
            changed = [target]
        elif action == "move":
            source, target = spot("from_"), spot("")
            changed = [source, target]
        else:
            raise ValueError(action)
        if not all(1 <= s[2] <= len(models.OnCallWeek.JOUR_FIELDS) for s in changed):
            raise ValueError("slot")
    except (KeyError, ValueError, User.DoesNotExist):
        raise BadRequest("Ogiltig förfrågan.")

    try:
        if action == "set":
            planning.set_jour(*target, user)
        else:
            planning.move_jour(source, target)
    except planning.OnCallWeekError as e:
        return JsonResponse({"error": str(e)}, status=400)

    weeks = {}
    for year, week, _slot in changed:
        ocw = models.OnCallWeek.objects.filter(year=year, week=week).first()
        jour = ocw.jour() if ocw else [None] * len(models.OnCallWeek.JOUR_FIELDS)
        weeks["%d-%d" % (year, week)] = {
            "jour": [u and {"id": u.pk, "name": display_name(u)} for u in jour],
        }
    return JsonResponse({"weeks": weeks})


@permission_required("baljan.add_semester")
@permission_required("baljan.change_semester")
@permission_required("baljan.delete_semester")
def admin_semester(request, name=None):
    if name is None:
        sem = (
            models.Semester.objects.current()
            or models.Semester.objects.upcoming().first()
            or models.Semester.objects.order_by("-start").first()
        )
    else:
        sem = get_object_or_404(models.Semester, name__exact=name)

    if request.method == "POST":
        if request.POST["task"] == "update_shifts":
            assert sem is not None
            WorkdistAdapter.recreate_shift_combinations(sem)

    tpl = {}
    tpl["semester"] = sem
    tpl["semesters"] = models.Semester.objects.order_by("-start").all()
    tpl["admin_semester_base_url"] = reverse("admin_semester")
    if sem:
        tpl["shifts"] = shifts = sem.shift_set.order_by("when", "span", "location")
        tpl["day_count"] = len(list(sem.date_range()))

        worker_shifts = shifts.exclude(enabled=False).exclude(span=1)
        tpl["worker_shift_count"] = worker_shifts.count()
        tpl["exam_period_count"] = worker_shifts.filter(exam_period=True).count()

    return render(request, "baljan/admin_semester.html", tpl)


def user_calendar(request, private_key):
    user = get_object_or_404(User, profile__private_key__exact=private_key)
    cal = ical.for_user(user)
    return HttpResponse(str(cal), content_type="text/calendar")


def high_score(request, location=None):
    if location is None or location == "None" or location == "":
        location = None
    else:
        location = int(location)

    tpl = {}

    if settings.STATS_CACHE_KEY:
        all_stats, fetched_stats = cache.get(stats.get_cache_key(location)) or []
    else:
        all_stats, fetched_stats = stats.compute_stats_for_location(
            location,
        )

    if request.user.is_authenticated:
        for inter in fetched_stats:
            if all(
                [request.user not in group["top_users"] for group in inter["groups"]]
            ):
                rank, score, is_staff = all_stats.get_rank_for_user(
                    inter["key"], request.user, location
                )
                clone = copy.copy(request.user)

                clone.num_orders = score
                clone.rank = rank
                inter["groups"][int(is_staff)]["top_users"].append(clone)

    tpl["stats"] = fetched_stats
    tpl["all_empty"] = all([x["empty"] for x in fetched_stats])
    tpl["locations"] = ((None, "Alla"),) + models.Located.LOCATION_CHOICES
    tpl["selected_location"] = location
    return render(request, "baljan/high_score.html", tpl)


def _skarm_payload(request):
    # ?nu=2025-11-13T10:07 previews another moment against old local data.
    now = request.GET.get("nu") if settings.DEBUG else None
    if not now:
        return dashboard.payload()
    try:
        now = datetime.fromisoformat(now)
    except ValueError:
        raise BadRequest("nu ska vara en tidpunkt som 2025-11-13T10:07")
    if timezone.is_naive(now):
        now = timezone.make_aware(now)
    return dashboard.payload(now, use_cache=False)


@require_GET
def skarm(request):
    return render(
        request,
        "baljan/skarm.html",
        {
            "payload": _skarm_payload(request),
            "show_top": request.GET.get("topplista") != "0",
        },
    )


@never_cache
@require_GET
def skarm_data(request):
    return JsonResponse(_skarm_payload(request))


@csrf_exempt
@require_POST
@phone.validate_46elks
@phone.get_from_user
def incoming_ivr_call(request):
    response = phone.compile_ivr_response(request)

    return JsonResponse(response)


@csrf_exempt
@require_POST
@phone.validate_46elks
@phone.get_from_user
def incoming_call(request):
    response = phone.compile_incoming_call_response(request)

    return JsonResponse(response)


@csrf_exempt
@require_POST
@phone.validate_46elks
def incoming_sms(request):
    from_number = request.POST.get("from", "")
    message = request.POST.get("message", "")

    slack_data = slack.compile_slack_sms_message(from_number, message)
    slack.send_message(slack_data, settings.SLACK_PHONE_WEBHOOK_URL, type="SMS")

    return JsonResponse({})


@csrf_exempt
@require_POST
@phone.validate_46elks
def post_call(request, location):
    location = int(location)
    from_number = request.POST.get("from", "")

    calls = request.POST.get("legs", None)
    if calls is None:
        logger.error("Unable to retreive calls")
        return JsonResponse({})
    calls = json.loads(calls)

    slack_data = slack.compile_slack_phone_message(
        from_number, calls, location=location
    )
    slack.send_message(slack_data, settings.SLACK_PHONE_WEBHOOK_URL, type="call")

    return JsonResponse({})


@csrf_exempt
def slack_events_handler(request):
    return slack.handler.handle(request)


def consent(request):
    if not request.user.is_authenticated:
        return redirect("/")

    if request.method == "POST":
        user = request.user
        user.profile.has_seen_consent = True
        user.profile.save()

        if is_worker(request.user):
            return redirect("/")

        if request.POST.get("consent") == "yes":
            consent_to_policy(user, AUTOMATIC_LIU_DETAILS)

            if "automatic_fullname" in request.POST:
                consent_to_policy(user, AUTOMATIC_FULLNAME)

            # Force re-login as this will update the username
            logout(request)
            return redirect(reverse("social:begin", args=["liu"]))
        else:
            # Make sure that personal information is erased before continuing
            revoke_automatic_liu_details(user)
            revoke_automatic_fullname(user)
            return redirect("/")

    if is_worker(request.user):
        return render(request, "baljan/consent_worker.html")
    else:
        return render(request, "baljan/consent.html")


def with_cors_headers(f):
    def add_cors_headers(*args, **kwargs):
        resp = f(*args, **kwargs)
        resp["Access-Control-Allow-Origin"] = "*"
        resp["Access-Control-Allow-Headers"] = "authorization, content-type"

        return resp

    return add_cors_headers


@csrf_exempt
@with_cors_headers
@transaction.atomic
def do_blipp(request):
    if request.method == "OPTIONS":
        return HttpResponse(status=200)

    config = _get_blipp_configuration(request)
    if config is None:
        return _json_error(403, "Felaktigt token")

    rfid = request.POST.get("id")
    if rfid is None:
        return _json_error(404, "Felaktigt användar-id")

    try:
        rfid_int = config.get_standardised_reader_output(rfid)
    except ValueError:
        return _json_error(400, "Felaktigt användar-id")
    user = None

    try:
        user = User.objects.select_related("profile").get(profile__card_id=rfid_int)
    except User.DoesNotExist:
        pass

    if user is None:
        # FIXME: We should try to find the card id in an external database here, but this requires
        #        that there is such a database, which there isn't. Check again after midsummer 2018.

        signed_rfid = rfidSigner.sign(str(rfid_int))
        return _json_error(
            404,
            "Blippkortet är inte kopplat till någon användare",
            signed_rfid=signed_rfid,
        )

    # We will always have a user at this point
    price = config.good.current_cost().cost
    is_coffee_free, has_cooldown = user.profile.has_free_blipp()

    if has_cooldown:
        try:
            latest_order = models.Order.objects.filter(accepted=True, user=user).latest(
                "put_at"
            )
            order_cooldown_date = latest_order.put_at + timedelta(
                seconds=settings.WORKER_COOLDOWN_SECONDS
            )
            current_time = datetime.now()

            # https://stackoverflow.com/questions/60003764/typeerror-cant-compare-offset-naive-and-offset-aware-datetimes
            can_order_again = current_time.timestamp() > order_cooldown_date.timestamp()

            if can_order_again is False:
                possible_responses = [
                    "Jisses, tänk på hjärtat!",
                    "Oj, den slank ner snabbt!",
                    "Varannan vatten hörru!",
                    "Nån ska högt i topplistan!",
                ]

                return _json_error(
                    402,
                    possible_responses[current_time.second % len(possible_responses)],
                    help_text="Vänta en stund innan du blippar igen",
                )
        except models.Order.DoesNotExist:  # FIXME: Not the best solution
            pass

    tz = pytz.timezone(settings.TIME_ZONE)

    if is_coffee_free:
        price = 0
    else:
        balance = user.profile.balance

        if balance <= 0:
            return _json_error(402, "Du har för lite pengar för att blippa")

        new_balance = max(balance - price, 0)
        user.profile.balance = new_balance
        user.profile.save()

    order = Order()
    order.location = config.location
    order.made = datetime.now(tz)
    order.put_at = datetime.now(tz)
    order.user = user
    order.paid = price if is_coffee_free else balance - new_balance
    order.currency = "SEK"
    order.accepted = True
    order.save()

    order_good = OrderGood()
    order_good.order = order
    order_good.good = config.good
    order_good.count = 1
    order_good.save()

    if is_coffee_free:
        user_balance = "unlimited"
        message = "Du har <b>∞ kr</b> kvar att blippa för"
    else:
        user_balance = user.profile.balance
        message = "Du har <b>%s kr</b> kvar att blippa för" % user_balance

    message += _coffee_challenge_blipp_message(user, order.put_at)

    return JsonResponse(
        {
            "message": message,
            "balance": user_balance,
            "paid": price,
            "theme_override": config.theme_override,
        }
    )


def _coffee_challenge_blipp_message(user, put_at):
    # A bonus line on the blipp screen; it must never cost anyone their coffee.
    # The savepoint keeps a failing query from poisoning do_blipp's transaction.
    try:
        with transaction.atomic():
            challenge = models.CoffeeChallenge.objects.filter(
                user=user, date=timezone.localtime(put_at).date()
            ).first()
            if challenge is None:
                return ""
            slots = challenge.slots()
        if any(s["missed"] for s in slots):
            return "<br>☕ Utmaning misslyckad – Du tar den nästa gång!"
        cups = sum(s["done"] for s in slots)
        total = len(slots)
        if cups == total:
            return "<br>☕ %d/%d – du är en <b>%s</b>!" % (cups, total, challenge.TITLE)
        return "<br>☕ Kaffeutmaningen: %d/%d – %d kvar!" % (cups, total, total - cups)
    except Exception:
        logger.exception("Could not build coffee challenge blipp message")
        return ""


def integrity(request):
    return render(request, "baljan/integrity.html")


def styrelsen(request):
    return render(request, "baljan/penalty_register.html")


def _get_blipp_configuration(request):
    if "authorization" in request.headers:
        authorization = request.headers["authorization"].split()
        if len(authorization) == 2:
            if authorization[0].lower() == "token":
                token = authorization[1]

                try:
                    return BlippConfiguration.objects.select_related("good").get(
                        token=token
                    )
                except BlippConfiguration.DoesNotExist:
                    return None

    return None


def _json_error(status_code, message, **kwargs):
    return JsonResponse({**kwargs, "message": message}, status=status_code)


@permission_required("baljan.self_and_friend_signup")
def semester_shifts(request, sem_name):
    # Get all shifts for the semester
    sem = get_object_or_404(models.Semester, name__exact=sem_name)

    pairs = sem.shiftcombination_set.order_by("label")

    if not pairs:
        raise Http404(
            "Inga passkombinationer kunde hittas för termin %s." % (sem_name,)
        )

    user = request.user

    # Update the users workable shifts
    if request.method == "POST":
        # Update the database to reflect the changed shifts in the form
        workable_shifts_form = forms.WorkableShiftsForm(request.POST, pairs=pairs)

        if workable_shifts_form.is_valid():
            for pair in pairs:
                combination_id = pair.label

                is_workable = workable_shifts_form.cleaned_data[
                    "workable-" + combination_id
                ]
                priority = workable_shifts_form.cleaned_data[
                    "priority-" + combination_id
                ]

                try:
                    db_combination = models.WorkableShift.objects.get(
                        user=user, semester=sem, combination=combination_id
                    )

                    if not is_workable:
                        db_combination.delete()
                    elif priority != db_combination.priority:
                        db_combination.priority = priority
                        db_combination.save()
                except models.WorkableShift.DoesNotExist:
                    if is_workable:
                        models.WorkableShift(
                            user=user,
                            semester=sem,
                            combination=combination_id,
                            priority=priority,
                        ).save()

        if is_ajax(request):
            return HttpResponse(json.dumps({"OK": True}))

    # Get the workable shifts for the user
    workable_shifts = models.WorkableShift.objects.filter(
        user=user, semester=sem
    ).order_by("priority")

    # Split the shifts into the users workable and non-workable shifts.
    # Is there a nicer way to do this?
    pairs_dict = {}
    for pair in pairs:
        pairs_dict[pair.label] = pair

    workable_arr = []
    for ws in workable_shifts:
        workable_arr.append(pairs_dict.pop(ws.combination))

    pairs_arr = list(pairs_dict.values())
    pairs_arr.sort(key=lambda x: x.label)  # is this nessecery?

    # Create form with checkboxes and priorities (position in table) of the shifts.
    workable_shifts_form = forms.WorkableShiftsForm(
        pairs=pairs, workable_shifts=workable_shifts
    )

    # Calculate the maximum number of shifts for any given shift combination.
    max_shifts = max(map(lambda x: x.shifts.count(), pairs))
    shift_numbers = list(range(1, max_shifts + 1))

    tz = pytz.timezone(settings.TIME_ZONE)
    now = datetime.now(tz).strftime("%H:%M:%S")

    tpl = {
        "pairs": pairs_arr,
        "workable_shifts": workable_arr,
        "form": workable_shifts_form,
        "semester": sem_name,
        "shift_numbers": shift_numbers,
        "now": now,
    }

    return render(request, "baljan/semester_shifts.html", tpl)


class OrderFilter(django_filters.FilterSet):
    put_at__gt = django_filters.DateFilter(field_name="put_at", lookup_expr="gt")
    put_at__lt = django_filters.DateFilter(field_name="put_at", lookup_expr="lt")
    paid = django_filters.NumberFilter()
    paid__gt = django_filters.NumberFilter(field_name="paid", lookup_expr="gt")
    paid__lt = django_filters.NumberFilter(field_name="paid", lookup_expr="lt")

    class Meta:
        model = models.Order
        fields = []


@require_GET
@permission_required("baljan.view_order")
def stats_order_heatmap(request):
    sns, plt, DataFrame = _plotting()
    f = OrderFilter(request.GET, queryset=models.Order.objects.all())

    orders = (
        f.qs.filter(accepted=True)
        .annotate(
            weekday=ExtractIsoWeekDay("put_at"),
            hour=ExtractHour("put_at"),
            minute=ExtractMinute("put_at"),
        )
        .annotate(
            quarter=Case(
                When(minute__gte=0, minute__lt=15, then=Value(0)),
                When(minute__gte=15, minute__lt=30, then=Value(15)),
                When(minute__gte=30, minute__lt=45, then=Value(30)),
                When(minute__gte=45, then=Value(45)),
                output_field=IntegerField(),
            )
        )
        .filter(weekday__lt=6, hour__gte=8, hour__lte=16)
        .values("weekday", "hour", "quarter")
        .annotate(count=Count("id"))
        .order_by("weekday", "hour", "quarter")
    )

    data = DataFrame()
    weekdays = ["Måndag", "Tisdag", "Onsdag", "Torsdag", "Fredag"]
    for timepoint in orders:
        data.at[
            weekdays[timepoint["weekday"] - 1],
            time(timepoint["hour"], timepoint["quarter"]),
        ] = int(timepoint["count"])

    sns.set_theme()
    plt.figure(figsize=(16, 9))
    plot = sns.heatmap(data, cbar=False, cmap="YlGnBu")
    plot.figure.autofmt_xdate()

    buffer = BytesIO()
    plot.get_figure().savefig(buffer, format="png")
    plt.close("all")
    buffer.seek(0)
    # return FileResponse(buffer, filename='heatmap.png')
    tpl = {
        "image_data": f"data:image/png;base64,{base64.b64encode(buffer.read()).decode()}",
        "filter": f,
    }
    return render(request, "baljan/stat_plot.html", tpl)


@require_GET
@permission_required("baljan.view_order")
def stats_blipp(request):
    sns, plt, DataFrame = _plotting()
    try:
        from_year = int(request.GET.get("from_year", 2022))  # TODO: improve filtering
    except ValueError:
        raise Http404("Året finns inte")

    balance_codes = (
        models.BalanceCode.objects.filter(
            used_at__isnull=False, used_at__year__gte=from_year
        )
        .values("used_at")
        .annotate(count=Sum("value"))
        .order_by("used_at")
    )
    orders = (
        models.Order.objects.filter(
            accepted=True, paid__gt=0, put_at__year__gte=from_year
        )
        .extra({"day": "date(put_at)"})
        .values("day")
        .annotate(count=Sum("paid"))
        .order_by("day")
    )

    bc_cumsum = 0
    bc_cumsums = []
    bc_dates = []
    for data in balance_codes:
        bc_dates.append(data["used_at"])
        bc_cumsum = bc_cumsum + data["count"]
        bc_cumsums.append(bc_cumsum)

    order_cumsum = 0
    order_cumsums = []
    order_dates = []
    for data in orders:
        order_dates.append(data["day"])
        order_cumsum = order_cumsum + data["count"]
        order_cumsums.append(order_cumsum)

    bc_data = DataFrame(index=bc_dates, data={"count": bc_cumsums})
    order_data = DataFrame(index=order_dates, data={"count": order_cumsums})

    sns.set_theme()
    plt.figure(figsize=(16, 9))
    plot = sns.relplot(
        data={
            "Kaffekort använda": bc_data.loc[:, "count"],
            "Blippat för": order_data.loc[:, "count"],
        },
        kind="line",
    )
    plot.figure.autofmt_xdate()
    plot.set_axis_labels("", "SEK")
    buffer = BytesIO()
    plot.savefig(buffer, format="png")
    plt.close("all")
    buffer.seek(0)
    # return FileResponse(buffer, filename='blippstats.png')
    tpl = {
        "image_data": f"data:image/png;base64,{base64.b64encode(buffer.read()).decode()}"
    }
    return render(request, "baljan/stat_plot.html", tpl)


@require_GET
@permission_required("baljan.view_order")
def stats_active_blipp_users(request):
    sns, plt, DataFrame = _plotting()
    f = OrderFilter(request.GET, queryset=models.Order.objects.all())

    orders = (
        f.qs.filter(accepted=True)
        .annotate(week=F("put_at__week"), year=F("put_at__year"))
        .order_by("year", "week")
        .values("week", "year")
        .annotate(num_users=Count("user_id", distinct=True))
        .annotate(num_purchases=Count("id"))
    )

    orders_data = []
    for data in orders:
        orders_data.append(
            {
                "when": f"{data['week']}-{data['year']} ({round(data['num_purchases'] / data['num_users'], 1)})",
                "num_users": data["num_users"],
                "num_purchases": data["num_purchases"],
                "avg_purchases": data["num_purchases"] / data["num_users"],
            }
        )
    order_data = DataFrame(data=orders_data)

    sns.set_theme()
    plt.figure(figsize=(16, 9))
    plot = sns.catplot(data=order_data, y="when", x="num_users", kind="bar")
    plot.set_axis_labels("Antal användare", "När (Antal köp per användare)")
    buffer = BytesIO()
    plot.savefig(buffer, format="png")
    plt.close("all")
    buffer.seek(0)
    # return FileResponse(buffer, filename='blippstats.png')
    tpl = {
        "image_data": f"data:image/png;base64,{base64.b64encode(buffer.read()).decode()}",
        "filter": f,
    }
    return render(request, "baljan/stat_plot.html", tpl)


class BookkeepForm(django_forms.Form):
    year = django_forms.IntegerField(
        label="År",
        required=True,
    )


@require_GET
@permission_required("baljan.view_order")
def bookkeep_view(request):
    form = BookkeepForm(request.GET)
    data = None

    past_year = False
    if form.is_valid():
        year = form.cleaned_data["year"]
        present = datetime.now()
        past_year = datetime(year + 1, 1, 1) < present
        data = bookkeep.get_bookkeep_data(year)

    return render(
        request,
        "baljan/bookkeep.html",
        {"form": form, "data": data, "past_year": past_year},
    )


@csrf_exempt
def wrapped_data(request: HttpRequest):
    if request.user is None or request.user.is_anonymous:
        return HttpResponse(status=401)

    # Only show the most recently generated semester. Users without data for
    # that semester should get "no data", not an old semester's Wrapped.
    latest = (
        models.Wrapped.objects.order_by("-semester__start")
        .values_list("semester_id", flat=True)
        .first()
    )
    wrapped = (
        models.Wrapped.objects.filter(user=request.user, semester_id=latest)
        .select_related("semester")
        .first()
    )

    if wrapped is None:
        raise BadRequest(_("Found no Wrapped data for user"))

    return JsonResponse({**wrapped.data, "semester": wrapped.semester.name})


@login_required
def coffee_challenge(request):
    user = request.user
    form = forms.CoffeeChallengeForm(request.POST or None, user=user)

    if request.method == "POST" and form.is_valid():
        challenge = models.CoffeeChallenge.objects.create(
            user=user, date=form.cleaned_data["date"]
        )
        return redirect("coffee_challenge_day", day=challenge.date.isoformat())

    return render(
        request,
        "baljan/coffee_challenge.html",
        {
            "form": form,
            "challenges": models.CoffeeChallenge.objects.filter(user=user),
            "slots": models.CoffeeChallenge.SLOTS,
            "title": models.CoffeeChallenge.TITLE,
        },
    )


def _challenge_for(request, day):
    try:
        day = date.fromisoformat(day)
    except ValueError:
        raise Http404
    return get_object_or_404(models.CoffeeChallenge, user=request.user, date=day)


@login_required
def coffee_challenge_day(request, day):
    challenge = _challenge_for(request, day)
    slots = challenge.slots()
    today = timezone.localdate()
    return render(
        request,
        "baljan/coffee_challenge_day.html",
        {
            "challenge": challenge,
            "slots": slots,
            "cups": sum(s["done"] for s in slots),
            "failed": any(s["missed"] for s in slots),
            "today": today,
            "is_today": challenge.date == today,
            "title": models.CoffeeChallenge.TITLE,
        },
    )


@login_required
@require_GET
def coffee_challenge_status(request, day):
    challenge = _challenge_for(request, day)
    slots = challenge.slots()
    return JsonResponse(
        {
            "cups": sum(s["done"] for s in slots),
            "total": len(slots),
            "done": [s["done"] for s in slots],
            "missed": [s["missed"] for s in slots],
        }
    )


@login_required
@require_POST
def coffee_challenge_delete(request, day):
    challenge = _challenge_for(request, day)
    if challenge.date > timezone.localdate():
        challenge.delete()
    return redirect("coffee_challenge")


class Stripe:
    @login_required
    def create_checkout(request: HttpRequest):
        if request.method != "POST":
            return redirect(reverse("credits"))

        product_id = request.POST.get("product_id", None)
        if product_id is None:
            raise BadRequest(_("Product ID was not provided"))

        product = models.Product.objects.filter(product_id__exact=product_id).first()
        if product is None:
            raise BadRequest(_("Product does not exist"))

        args = {}

        # Automatically providing an email adress would mean we have to explain
        # in out policy why we share it.
        # if request.user.email:
        #     args["customer_email"] = request.user.email

        checkout_session = stripe.checkout.Session.create(
            line_items=[
                {
                    "price": product.price_id,
                    "quantity": 1,
                },
            ],
            mode="payment",
            success_url=request.build_absolute_uri(
                reverse("checkout-success"),
            )
            + "?session_id={CHECKOUT_SESSION_ID}",
            cancel_url=request.build_absolute_uri(
                reverse("checkout-cancel"),
            ),
            client_reference_id=request.user.id,
            metadata={"product_id": product.id},
            consent_collection={"terms_of_service": "required"},
            custom_text={
                "terms_of_service_acceptance": {
                    "message": "Jag godkänner [regler och villkor för internetköp](https://www.baljan.org/static/internetkopspolicy.pdf)",
                },
            },
            **args,
        )

        return redirect(to=checkout_session.url, permanent=False)

    @login_required
    def success_checkout(request: HttpRequest):
        if request.method != "GET":
            return HttpResponse(status=405)
        if "session_id" not in request.GET:
            return HttpResponse(status=400)

        session_id = request.GET["session_id"]

        credits_redirect = redirect(reverse("credits"))

        if checkout := stripe.checkout.Session.retrieve(session_id):
            messages.add_message(
                request,
                messages.SUCCESS,
                _(
                    "Thank you for your purchase! You've refilled your card with %(amount)d %(currency)s"
                )
                % {
                    "amount": checkout.amount_total / 100,
                    "currency": checkout.currency.upper(),
                },
            )

        return credits_redirect

    @login_required
    def cancel_checkout(request: HttpRequest):
        messages.add_message(
            request,
            messages.ERROR,
            _("Your purchase was cancelled."),
            extra_tags="danger",
        )

        # TODO: maybe we need to cancel the paymentintent here, but maybe not.
        # They get cancelled within 24 hours
        # https://stackoverflow.com/questions/70264115/stripe-cancel-url-does-not-cancel-the-payment-so-stripe-does-not-send-a-cancels

        return redirect(reverse("credits"))

    @csrf_exempt
    def events(request: HttpRequest):
        payload = request.body
        sig_header = request.META["HTTP_STRIPE_SIGNATURE"]
        event = None

        try:
            event = stripe.Webhook.construct_event(
                payload, sig_header, settings.STRIPE_ENDPOINT_SECRET
            )
        except ValueError:
            return HttpResponse(status=400)
        except SignatureVerificationError:
            return HttpResponse(status=400)

        if event.type == "checkout.session.completed":
            checkout_session = event.data.object

            purchase = models.Purchase.objects.create(
                product_id=checkout_session["metadata"]["product_id"],
                user_id=checkout_session["client_reference_id"],
                session_id=checkout_session["id"],
                value=checkout_session["amount_total"] / 100,
                currency=checkout_session["currency"].upper(),
            )

            creditsmodule.digital_refill(purchase)
        elif event.type == "product.updated":
            prev = event.data.previous_attributes
            obj = event.data.object

            if product := models.Product.objects.filter(product_id=obj["id"]).first():
                updated_fields = {
                    field.name
                    for field in models.Product._meta.get_fields()
                    if field.concrete
                }
                matching = prev.keys() & updated_fields

                for key in matching:
                    setattr(product, key, obj[key])

                product.save()

        return HttpResponse(status=200)


class Google:
    @csrf_exempt
    @require_POST
    def pubsub(request):
        # FIXME: Needs authentication from google https://cloud.google.com/pubsub/docs/authenticate-push-subscriptions
        data = json.loads(request.body)

        message = data["message"]["data"]
        decoded_message = json.loads(base64.b64decode(message).decode("utf-8"))

        messages = google.get_new_messages(decoded_message.get("historyId"))

        for message in messages:
            data = slack.generate_support_embed(message)
            slack.send_message(data, settings.SLACK_SUPPORT_WEBHOOK_URL, type="email")

        return JsonResponse({})
