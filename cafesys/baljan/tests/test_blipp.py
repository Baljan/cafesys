import json
from datetime import date, timedelta
from unittest import mock

from django.conf import settings
from django.contrib.auth.models import Group, Permission, User
from django.test import Client, TestCase
from django.utils import timezone

from cafesys.baljan import blipp, models, tasks

ORIGIN = "http://localhost:3000"


def make_user(name, group=None, **profile):
    user = User.objects.create_user(name, password="x")
    models.Profile.objects.filter(user=user).update(has_seen_consent=True, **profile)
    if group:
        user.groups.add(Group.objects.get_or_create(name=group)[0])
    return User.objects.get(pk=user.pk)


def make_manager(name, **profile):
    group = Group.objects.get_or_create(name="IT")[0]
    group.permissions.add(Permission.objects.get(codename="manage_blipp"))
    return make_user(name, "IT", **profile)


def drink(user, n, put_at=None):
    for _ in range(n):
        models.Order.objects.create(user=user, paid=0, put_at=put_at or timezone.now())


class BlippTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.today = timezone.localdate()
        cls.good = models.Good.objects.create(title="Kaffe")
        models.GoodCost.objects.create(
            good=cls.good, cost=5, currency="SEK", from_date=date(2000, 1, 1)
        )
        cls.config = models.BlippConfiguration.objects.create(
            name="Baljan", good=cls.good, token="hemlig"
        )
        cls.other = models.BlippConfiguration.objects.create(
            name="Byttan", good=cls.good, token="annan", location=1
        )


class RankTestCase(BlippTestCase):
    def test_no_blipp_today_gives_no_rank(self):
        user = make_user("a")
        drink(user, 1, timezone.now() - timedelta(days=1))
        self.assertIsNone(blipp.today_rank(user))

    def test_distance_to_the_others(self):
        users = [make_user(n) for n in "abcd"]
        for user, n in zip(users, (7, 4, 4, 1)):
            drink(user, n)
        ranks = [blipp.today_rank(u) for u in users]
        self.assertEqual([r["behind"] for r in ranks], [None, 3, 3, 3])
        self.assertEqual([r["ahead"] for r in ranks], [3, 3, 3, None])
        self.assertEqual([r["tied"] for r in ranks], [False, True, True, False])

    def test_alone_today(self):
        user = make_user("a")
        drink(user, 2)
        rank = blipp.today_rank(user)
        self.assertEqual(
            (rank["position"], rank["behind"], rank["ahead"], rank["tied"]),
            (1, None, None, False),
        )

    def test_ties_share_a_place(self):
        users = [make_user(n) for n in "abcd"]
        for user, n in zip(users, (3, 2, 2, 1)):
            drink(user, n)
        self.assertEqual([blipp.today_rank(u)["position"] for u in users], [1, 2, 2, 3])

    def test_orders_from_other_days_do_not_count(self):
        user, rival = make_user("a"), make_user("b")
        drink(user, 1)
        drink(rival, 5, timezone.now() - timedelta(days=1))
        rank = blipp.today_rank(user)
        self.assertEqual((rank["position"], rank["count"]), (1, 1))

    def test_staff_and_customers_compete_separately(self):
        customer, worker = make_user("a"), make_user("b", settings.WORKER_GROUP)
        board = make_user("c", settings.BOARD_GROUP)
        drink(customer, 1)
        drink(worker, 5)
        drink(board, 9)
        self.assertEqual(blipp.today_rank(customer)["position"], 1)
        self.assertEqual(blipp.today_rank(customer)["group"], "customers")
        self.assertEqual(blipp.today_rank(worker)["position"], 2)

    def test_hidden_profiles_neither_get_nor_take_a_place(self):
        hidden, user = make_user("a", show_profile=False), make_user("b")
        drink(hidden, 5)
        drink(user, 1)
        self.assertIsNone(blipp.today_rank(hidden))
        self.assertEqual(blipp.today_rank(user)["position"], 1)

    def test_same_places_as_the_high_score_page(self):
        from cafesys.baljan import stats

        for name, n in zip("abcde", (4, 3, 3, 2, 1)):
            drink(make_user(name), n)
        drink(make_user("f", settings.WORKER_GROUP), 2)
        drink(make_user("g", settings.WORKER_GROUP), 1)
        drink(make_user("h", show_profile=False), 8)
        groups = stats.compute_stats("today")["groups"]
        shown = [u for g in groups for u in g["top_users"]]
        self.assertEqual(len(shown), 7)
        for u in shown:
            self.assertEqual(blipp.today_rank(u)["position"], u.rank)


class DoBlippTestCase(BlippTestCase):
    def do_blipp(self):
        return self.client.post(
            "/do-blipp", {"id": "1234"}, HTTP_AUTHORIZATION="Token hemlig"
        )

    def setUp(self):
        self.user = make_user("a", card_id=1234, balance=100)

    def test_rank_includes_this_blipp(self):
        rank = self.do_blipp().json()["rank"]
        self.assertEqual((rank["position"], rank["count"]), (1, 1))

    def test_rank_can_be_turned_off(self):
        models.BlippConfiguration.objects.update(show_rank=False)
        self.assertIsNone(self.do_blipp().json()["rank"])

    def test_a_failing_rank_does_not_cost_the_coffee(self):
        with mock.patch.object(blipp, "today_rank", side_effect=RuntimeError):
            resp = self.do_blipp()
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(resp.json()["rank"])
        self.assertEqual(models.Order.objects.count(), 1)

    def test_bad_tokens_are_refused(self):
        for header in ("", "Token", "Token ", "Token fel", "Bearer hemlig"):
            resp = self.client.post(
                "/do-blipp", {"id": "1234"}, HTTP_AUTHORIZATION=header
            )
            self.assertEqual(resp.status_code, 403, header)


class ScheduleTestCase(BlippTestCase):
    def setUp(self):
        models.BlippThemeSchedule.objects.all().delete()  # the old themes

    def add(self, theme, start=0, end=0, blipp=None):
        return models.BlippThemeSchedule.objects.create(
            theme=theme,
            start=self.today + timedelta(days=start),
            end=self.today + timedelta(days=end),
            blipp=blipp,
        )

    def themes(self, **headers):
        resp = self.client.get("/blipp/schedule", **headers)
        self.assertEqual(resp.status_code, 200)
        return [e["theme"] for e in resp.json()["schedule"]]

    def test_past_entries_are_left_out(self):
        self.add("igår", -2, -1)
        self.add("idag")
        self.add("sen", 5, 6)
        self.assertCountEqual(self.themes(), ["idag", "sen"])

    def test_the_most_specific_comes_first(self):
        self.add("lång", -10, 10)
        self.add("egen", -20, 10, self.config)
        self.add("kort", -1, 1)
        self.add("annan", 0, 0, self.other)
        self.assertEqual(
            self.themes(HTTP_AUTHORIZATION="Token hemlig"), ["egen", "kort", "lång"]
        )
        self.assertEqual(self.themes(), ["kort", "lång"])

    def test_what_is_repeated_gives_way(self):
        jul = self.add("jul", 0, 20)
        models.BlippThemeSchedule.objects.filter(pk=jul.pk).update(repeat="yearly")
        self.add("fest", -5, 2)
        self.assertEqual(self.themes()[0], "fest")
        self.assertGreater(self.themes().count("jul"), 1)

    def on(self, entry, year):
        days = entry.occurrences(date(year, 1, 1))
        return [(str(a), str(b)) for a, b in days if a.year <= year <= b.year]

    def test_repetition(self):
        def entry(start, end, repeat="yearly"):
            return models.BlippThemeSchedule(
                theme="x",
                start=date.fromisoformat(start),
                end=date.fromisoformat(end),
                repeat=repeat,
            )

        semla = entry("2026-02-17", "2026-02-17", "easter")
        for year, day in ((2027, "02-09"), (2028, "02-29"), (2030, "03-05")):
            self.assertEqual(self.on(semla, year), [(f"{year}-{day}",) * 2])
        new_year = entry("2026-12-20", "2027-01-06")
        self.assertEqual(
            self.on(new_year, 2030),
            [("2029-12-20", "2030-01-06"), ("2030-12-20", "2031-01-06")],
        )
        leap = entry("2028-02-29", "2028-02-29")
        self.assertEqual(self.on(leap, 2029), [("2029-02-28", "2029-02-28")])
        # Not before the first time
        self.assertEqual(self.on(leap, 2027), [])
        self.assertEqual(self.on(entry("2026-01-01", "2026-01-01", ""), 2027), [])


class AdminTestCase(BlippTestCase):
    def setUp(self):
        models.BlippThemeSchedule.objects.all().delete()  # the old themes
        self.manager = make_manager("it")

    def send(self, method, url, data=None):
        return self.client.generic(
            method,
            url,
            data if isinstance(data, str) else json.dumps(data),
            content_type="application/json",
        )

    def entry(self, **kwargs):
        return {
            "theme": "easter",
            "start": "2098-04-01",
            "end": "2098-04-03",
            "blipp": None,
            "repeat": "",
            **kwargs,
        }

    def test_every_endpoint_needs_the_permission(self):
        entry = models.BlippThemeSchedule.objects.create(
            theme="x", start=self.today, end=self.today
        )
        calls = [
            ("GET", "/blipp/admin"),
            ("POST", "/blipp/admin/schedule"),
            ("PATCH", f"/blipp/admin/schedule/{entry.pk}"),
            ("DELETE", f"/blipp/admin/schedule/{entry.pk}"),
            ("PATCH", f"/blipp/admin/blipps/{self.config.pk}"),
        ]
        for method, url in calls:
            self.assertEqual(self.send(method, url, {}).status_code, 401, url)
        # Not even the board, unless somebody gives it to them
        for group in (settings.WORKER_GROUP, settings.BOARD_GROUP):
            self.client.force_login(make_user(group, group))
            for method, url in calls:
                self.assertEqual(self.send(method, url, {}).status_code, 403, url)
        self.assertTrue(models.BlippThemeSchedule.objects.exists())

    def test_overview_never_leaks_tokens(self):
        self.client.force_login(self.manager)
        resp = self.client.get("/blipp/admin")
        self.assertEqual(
            [b["name"] for b in resp.json()["blipps"]], ["Baljan", "Byttan"]
        )
        self.assertNotContains(resp, "hemlig")

    def test_create_change_and_delete(self):
        self.client.force_login(self.manager)
        resp = self.send("POST", "/blipp/admin/schedule", self.entry())
        self.assertEqual(resp.status_code, 201)
        pk = resp.json()["id"]
        once = {"theme": "easter", "start": "2098-04-01", "end": "2098-04-03"}
        self.assertEqual(
            resp.json(), {"id": pk, "by": "it", "next": once, **self.entry()}
        )
        overview = self.client.get("/blipp/admin").json()
        self.assertEqual(overview["coming"], [{**once, "blipp": None}])
        self.assertEqual(
            models.BlippThemeSchedule.objects.get().created_by, self.manager
        )

        url = f"/blipp/admin/schedule/{pk}"
        resp = self.send("PATCH", url, {"end": "2098-04-09", "blipp": self.other.pk})
        self.assertEqual(resp.json()["end"], "2098-04-09")
        self.assertEqual(resp.json()["blipp"], self.other.pk)
        self.assertEqual(resp.json()["start"], "2098-04-01")

        self.assertEqual(self.send("DELETE", url).status_code, 204)
        self.assertFalse(models.BlippThemeSchedule.objects.exists())

    def test_bad_input_is_a_400(self):
        self.client.force_login(self.manager)
        for data in (
            "inte json",
            [],
            {},
            self.entry(theme=""),
            self.entry(repeat="ibland"),
            self.entry(repeat="yearly"),  # too far away
            self.entry(start="2027-01-01", end="2028-01-01", repeat="yearly"),
            self.entry(end="2098-03-01"),
            self.entry(start="igår"),
            self.entry(start=5),
            self.entry(blipp=9999),
            self.entry(blipp="x"),
        ):
            resp = self.send("POST", "/blipp/admin/schedule", data)
            self.assertEqual(resp.status_code, 400, data)
            self.assertTrue(resp.json()["message"])
        self.assertFalse(models.BlippThemeSchedule.objects.exists())

    def test_blipp_settings_cannot_touch_the_token(self):
        models.BlippConfiguration.objects.update(good=None)
        self.client.force_login(self.manager)
        resp = self.send(
            "PATCH",
            f"/blipp/admin/blipps/{self.config.pk}",
            {"show_rank": False, "theme_override": "pi", "token": "ny"},
        )
        self.assertEqual(resp.status_code, 200)
        self.config.refresh_from_db()
        self.assertEqual(self.config.token, "hemlig")
        self.assertFalse(self.config.show_rank)
        self.assertEqual(self.config.theme_override, "pi")

    def test_csrf_token_from_overview_works_across_origins(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.manager)
        resp = client.get("/blipp/admin", HTTP_ORIGIN=ORIGIN)
        self.assertEqual(resp["Access-Control-Allow-Origin"], ORIGIN)
        self.assertEqual(resp["Access-Control-Allow-Credentials"], "true")

        def create(**headers):
            return client.post(
                "/blipp/admin/schedule",
                self.entry(),
                content_type="application/json",
                HTTP_ORIGIN=ORIGIN,
                **headers,
            ).status_code

        self.assertEqual(create(), 403)
        self.assertEqual(create(HTTP_X_CSRFTOKEN=resp.json()["csrf_token"]), 201)


class KioskTestCase(BlippTestCase):
    """What a blipp and the admin page tell each other."""

    TOKEN = {"HTTP_AUTHORIZATION": "Token hemlig"}

    def setUp(self):
        self.manager = make_manager("s", balance=0)
        self.client.force_login(self.manager)

    def fetch(self, query="?version=abc&showing=pi", **headers):
        return self.client.get(
            f"/blipp/schedule{query}", **(headers or self.TOKEN)
        ).json()

    def admin(self, pk=None):
        blipps = self.client.get("/blipp/admin").json()["blipps"]
        return next(b for b in blipps if b["id"] == (pk or self.config.pk))

    def patch(self, **values):
        return self.client.patch(
            f"/blipp/admin/blipps/{self.config.pk}",
            values,
            content_type="application/json",
        )

    def test_a_blipp_in_use_is_seen(self):
        self.assertIsNone(self.admin()["seen_ago"])
        self.fetch("")  # somebody trying the page out
        self.fetch(HTTP_AUTHORIZATION="Token fel")
        self.assertIsNone(self.admin()["seen_ago"])
        self.fetch()
        blipp_json = self.admin()
        self.assertLess(blipp_json["seen_ago"], 5)
        self.assertEqual((blipp_json["version"], blipp_json["showing"]), ("abc", "pi"))
        self.assertFalse(blipp_json["offline"])
        self.assertIsNone(self.admin(self.other.pk)["seen_ago"])
        self.fetch(f"?version={'x' * 500}&showing={'y' * 500}")
        self.assertEqual(len(self.admin()["version"]), 40)

    def test_locked_theme_comes_with_the_schedule(self):
        self.patch(theme_override="pi")
        self.assertEqual(self.fetch()["theme_override"], "pi")
        self.assertNotIn("theme_override", self.client.get("/blipp/schedule").json())

    def test_reload(self):
        before = self.fetch()["reload_count"]
        url = f"/blipp/admin/blipps/{self.config.pk}/reload"
        self.assertEqual(self.client.post(url).status_code, 204)
        self.assertEqual(self.fetch()["reload_count"], before + 1)
        self.client.force_login(make_user("a"))
        self.assertEqual(self.client.post(url).status_code, 403)

    def test_message_disappears_by_itself(self):
        soon = timezone.now() + timedelta(hours=1)
        resp = self.patch(message="Trasig", message_until=soon.isoformat())
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.fetch()["message"], "Trasig")
        with mock.patch.object(
            timezone, "now", return_value=soon + timedelta(minutes=1)
        ):
            self.assertEqual(
                self.config.__class__.objects.get(pk=self.config.pk).current_message(),
                "",
            )
        self.patch(message="Tills vidare", message_until=None)
        self.assertEqual(self.admin()["message"], "Tills vidare")
        self.assertEqual(self.patch(message="x" * 201).status_code, 400)
        self.assertEqual(self.patch(message_until="snart").status_code, 400)

    def test_price_is_shown_and_needed(self):
        self.assertEqual((self.admin()["good"], self.admin()["price"]), ("Kaffe", 5))
        make_user("a", card_id=1234, balance=100)
        models.BlippConfiguration.objects.update(good=None)
        self.assertIsNone(self.admin()["price"])
        resp = self.client.post("/do-blipp", {"id": "1234"}, **self.TOKEN)
        self.assertEqual(resp.status_code, 500)
        self.assertIn("pris", resp.json()["message"])
        self.assertFalse(models.Order.objects.exists())

    def test_coffee_challenge_comes_without_html(self):
        user = make_user("a", card_id=1234, balance=100)
        models.CoffeeChallenge.objects.create(user=user, date=self.today)
        resp = self.client.post("/do-blipp", {"id": "1234"}, **self.TOKEN).json()
        self.assertIn("☕", resp["challenge"])
        self.assertNotIn("<", resp["challenge"])

        self.assertEqual(self.patch(show_challenge="x").status_code, 400)
        self.assertEqual(self.patch(show_challenge=False).status_code, 200)
        self.assertFalse(self.admin()["show_challenge"])
        resp = self.client.post("/do-blipp", {"id": "1234"}, **self.TOKEN).json()
        self.assertEqual(resp["challenge"], "")
        self.assertNotIn("☕", resp["message"])


class OfflineAlertTestCase(BlippTestCase):
    def check(self, hour=12, url="https://slack.example/"):
        noon = timezone.localtime().replace(hour=hour, minute=0)
        with (
            self.settings(SLACK_BLIPP_WEBHOOK_URL=url),
            mock.patch("cafesys.baljan.slack.send_message") as send,
            mock.patch.object(timezone, "now", return_value=noon),
        ):
            tasks.check_blipps()
        return [c.args[0]["text"] for c in send.call_args_list]

    def seen(self, minutes_before_noon):
        noon = timezone.localtime().replace(hour=12, minute=0)
        models.BlippConfiguration.objects.filter(pk=self.config.pk).update(
            last_seen=noon - timedelta(minutes=minutes_before_noon)
        )

    def test_tells_once_when_it_goes_quiet_and_once_when_it_is_back(self):
        models.Shift.objects.all().delete()
        self.seen(20)
        self.assertEqual(self.check(), [])  # closed today
        models.Shift.objects.bulk_create(
            [
                models.Shift(
                    semester=models.Semester.objects.create(
                        name="HT2098", start=self.today, end=self.today
                    ),
                    when=self.today,
                    span=1,
                    location=0,
                )
            ]
        )
        self.assertEqual(self.check(url=""), [])
        self.assertEqual(self.check(hour=20), [])
        [text] = self.check()
        self.assertIn("Baljan", text)
        self.assertEqual(self.check(), [])
        self.seen(1)
        self.assertIn("igång", self.check()[0])
        self.assertEqual(self.check(), [])
