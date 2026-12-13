from datetime import date, timedelta

from django.conf import settings
from django.contrib.auth.models import Group, Permission, User
from django.core import mail
from django.test import TestCase
from django.urls import resolve, reverse
from django.utils import timezone

from cafesys.baljan.forms import GiftCardOrderForm
from cafesys.baljan.models import (
    GIFT_CARD_LEAD_DAYS,
    GIFT_CARD_PRICE,
    GIFT_CARD_VALID_DAYS,
    GiftCardOrder,
    Semester,
)
from cafesys.celery import app as celery_app


def weekday_in(days):
    day = timezone.localdate() + timedelta(days=days)
    while day.weekday() in (5, 6):
        day += timedelta(days=1)
    return day


def payload(**overrides):
    data = {
        "orderer": "Anna Andersson",
        "ordererEmail": "anna@example.com",
        "phoneNumber": "0700000000",
        "association": "Testsektionen",
        "org": "5566778899",
        "count": 10,
        "date": weekday_in(GIFT_CARD_LEAD_DAYS).isoformat(),
        "other": "",
        "acceptRules": "on",
    }
    data.update(overrides)
    return data


def make_order(**kwargs):
    defaults = {
        "orderer": "Anna Andersson",
        "orderer_email": "anna@example.com",
        "orderer_phone": "0700000000",
        "association": "Testsektionen",
        "org_number": "5566778899",
        "count": 10,
        "date": weekday_in(GIFT_CARD_LEAD_DAYS),
    }
    defaults.update(kwargs)
    return GiftCardOrder.objects.create(**defaults)


class EagerCeleryMixin:
    def setUp(self):
        celery_app.conf.task_always_eager = True
        celery_app.conf.task_eager_propagates = True
        self.addCleanup(setattr, celery_app.conf, "task_always_eager", False)
        self.addCleanup(setattr, celery_app.conf, "task_eager_propagates", False)


class GiftCardOrderFormTestCase(TestCase):
    def test_accepts_a_date_three_weeks_ahead(self):
        self.assertTrue(GiftCardOrderForm(payload()).is_valid())

    def test_refuses_a_date_too_soon(self):
        form = GiftCardOrderForm(payload(date=weekday_in(7).isoformat()))
        self.assertFalse(form.is_valid())
        self.assertIn("3 veckor", form.errors["date"][0])

    def test_refuses_weekends(self):
        day = timezone.localdate() + timedelta(days=GIFT_CARD_LEAD_DAYS + 7)
        saturday = day + timedelta(days=(5 - day.weekday()) % 7)
        form = GiftCardOrderForm(payload(date=saturday.isoformat()))
        self.assertIn("date", form.errors)

    def test_needs_at_least_one_card(self):
        self.assertIn("count", GiftCardOrderForm(payload(count=0)).errors)

    def test_needs_an_organisation_number(self):
        self.assertIn("org", GiftCardOrderForm(payload(org="")).errors)

    def test_rules_must_be_accepted(self):
        data = payload()
        del data["acceptRules"]
        self.assertIn("acceptRules", GiftCardOrderForm(data).errors)


class GiftCardOrderModelTestCase(TestCase):
    def test_price_is_coffee_klagg_and_print(self):
        self.assertEqual(GIFT_CARD_PRICE, 9 + 9 + 2)
        self.assertEqual(make_order(count=3).total_price, 3 * GIFT_CARD_PRICE)

    def test_delivering_dates_the_cards(self):
        order = make_order(status=GiftCardOrder.Status.APPROVED)
        order.set_status(GiftCardOrder.Status.DELIVERED, handled_by_name="Bo")
        today = timezone.localdate()
        self.assertEqual(order.issued_on, today)
        self.assertEqual(order.expires_on, today + timedelta(days=GIFT_CARD_VALID_DAYS))

    def test_undoing_a_delivery_clears_the_date(self):
        order = make_order(
            status=GiftCardOrder.Status.DELIVERED, issued_on=timezone.localdate()
        )
        order.set_status(GiftCardOrder.Status.APPROVED, handled_by_name="Bo")
        self.assertIsNone(order.issued_on)


class PublicGiftCardOrderTestCase(EagerCeleryMixin, TestCase):
    def test_route_is_not_taken_by_the_token_page(self):
        url = reverse("gift_card_order_form")
        self.assertEqual(resolve(url).url_name, "gift_card_order_form")

    def test_page_shows_the_rules(self):
        response = self.client.get(reverse("gift_card_order_form"))
        self.assertContains(response, "Regler för presentkort")
        self.assertContains(response, "Lyxklägg ingår inte")

    def test_catering_tab_still_renders(self):
        response = self.client.get(reverse("order_from_us"))
        self.assertContains(response, "Hur mycket kan man beställa?")
        self.assertContains(response, reverse("gift_card_order_form"))

    def test_submitting_stores_and_mails(self):
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(reverse("gift_card_order_form"), payload())
        self.assertRedirects(response, reverse("gift_card_order_form"))

        order = GiftCardOrder.objects.get()
        self.assertEqual(order.count, 10)
        self.assertEqual(order.status, GiftCardOrder.Status.PENDING)
        self.assertEqual(order.unit_price, GIFT_CARD_PRICE)

        recipients = sorted(m.to[0] for m in mail.outbox)
        self.assertEqual(
            recipients, sorted([settings.CATERING_EMAIL, "anna@example.com"])
        )

    def test_invalid_submission_stores_nothing(self):
        response = self.client.post(
            reverse("gift_card_order_form"), payload(date=weekday_in(3).isoformat())
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(GiftCardOrder.objects.exists())
        self.assertEqual(mail.outbox, [])


class BoardGiftCardOrderTestCase(EagerCeleryMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        today = date.today()
        Semester.objects.create(
            name="HT26",
            start=today - timedelta(days=30),
            end=today + timedelta(days=120),
        )
        cls.permission = Permission.objects.get(codename="manage_catering_orders")

    def login(self, with_permission=True):
        user = User.objects.create(username="board")
        if with_permission:
            group, _ = Group.objects.get_or_create(name=settings.BOARD_GROUP)
            group.permissions.add(self.permission)
            user.groups.add(group)
        profile = user.profile
        profile.has_seen_consent = True
        profile.save()
        self.client.force_login(user)

    def test_needs_the_permission(self):
        self.login(with_permission=False)
        order = make_order()
        for url in (reverse("gift_card_orders"), order.get_absolute_url()):
            self.assertNotEqual(self.client.get(url).status_code, 200)

    def test_list_and_detail_render(self):
        self.login()
        order = make_order()
        response = self.client.get(reverse("gift_card_orders"))
        self.assertContains(response, order.association)
        self.assertContains(self.client.get(order.get_absolute_url()), "Godkänn")

    def test_approving_mails_the_orderer(self):
        self.login()
        order = make_order()
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(
                order.get_absolute_url(),
                {"task": "approve", "handled_by_name": "Bo", "staff_message": "Hej"},
            )
        order.refresh_from_db()
        self.assertEqual(order.status, GiftCardOrder.Status.APPROVED)
        self.assertEqual(order.handled_by_name, "Bo")
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("godkänd", mail.outbox[0].subject)
        self.assertEqual(mail.outbox[0].to, ["anna@example.com"])

    def test_denying_mails_the_orderer(self):
        self.login()
        order = make_order()
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(
                order.get_absolute_url(), {"task": "deny", "handled_by_name": "Bo"}
            )
        order.refresh_from_db()
        self.assertEqual(order.status, GiftCardOrder.Status.DENIED)
        self.assertIn("nekad", mail.outbox[0].subject)

    def test_deciding_needs_a_name(self):
        self.login()
        order = make_order()
        self.client.post(order.get_absolute_url(), {"task": "approve"})
        order.refresh_from_db()
        self.assertTrue(order.is_pending)
        self.assertEqual(mail.outbox, [])

    def test_status_change_follows_the_transitions(self):
        self.login()
        order = make_order()
        self.client.post(
            order.get_absolute_url(),
            {"task": "status", "status": "delivered", "handled_by_name": "Bo"},
        )
        order.refresh_from_db()
        self.assertTrue(order.is_pending)

        order.status = GiftCardOrder.Status.APPROVED
        order.save()
        self.client.post(
            order.get_absolute_url(),
            {"task": "status", "status": "delivered", "handled_by_name": "Bo"},
        )
        order.refresh_from_db()
        self.assertEqual(order.status, GiftCardOrder.Status.DELIVERED)
        self.assertEqual(order.issued_on, timezone.localdate())
        self.assertEqual(mail.outbox, [])
