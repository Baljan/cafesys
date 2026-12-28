import io
import json
from datetime import timedelta
from unittest import mock

from celery.exceptions import Retry
from django.conf import settings
from django.contrib.auth.models import Permission, User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.utils import timezone
from PIL import Image

from cafesys.baljan import blipp, github, models, tasks


def picture(kind="PNG", size=(2, 2), frames=1):
    file = io.BytesIO()
    # Different colors, as equal frames are merged
    images = [Image.new("RGB", size, (i % 256, i // 256, 0)) for i in range(frames)]
    extra = {"save_all": True, "append_images": images[1:]} if frames > 1 else {}
    images[0].save(file, kind, **extra)
    return file.getvalue()


PNG = picture()


class FakeGithub:
    """Answers like the Git Data API, for one branch."""

    def __init__(self):
        self.files, self.blobs, self.trees, self.commits = {}, {}, {}, {}
        self.messages, self.served = [], True
        self.conflicts = 0
        self.head = "c0"
        self.trees["t0"], self.commits["c0"] = {}, "t0"

    def call(self, method, path, data=None):
        if path == "blobs":
            sha = f"b{len(self.blobs)}"
            self.blobs[sha] = data["content"]
            return {"sha": sha}
        if path == "ref/heads/main":
            return {"object": {"sha": self.head}}
        if method == "GET" and path.startswith("commits/"):
            return {"tree": {"sha": self.commits[path.split("/")[1]]}}
        if path == "trees":
            files = dict(self.trees[data["base_tree"]])
            for entry in data["tree"]:
                if entry["sha"] is None:
                    del files[entry["path"]]
                else:
                    assert entry["sha"] in self.blobs
                    files[entry["path"]] = entry["sha"]
            sha = f"t{len(self.trees)}"
            self.trees[sha] = files
            return {"sha": sha}
        if path == "commits":
            sha = f"c{len(self.commits)}"
            self.commits[sha] = data["tree"]
            self.messages.append(data["message"])
            return {"sha": sha}
        if method == "PATCH" and path == "refs/heads/main":
            if self.conflicts:
                self.conflicts -= 1
                raise github.GithubError("not a fast forward")
            self.head = data["sha"]
            return {}
        raise AssertionError((method, path))

    def live(self, name, check):
        return self.served and name in self.trees[self.commits[self.head]]

    def names(self):
        return set(self.trees[self.commits[self.head]])


@override_settings(
    BLIPP_THEMES_TOKEN="t",
    BLIPP_THEMES_URL="https://teman.example/x/",
)
class ThemeTestCase(TestCase):
    def setUp(self):
        self.github = FakeGithub()
        for name, fake in (("_call", self.github.call), ("is_live", self.github.live)):
            patcher = mock.patch.object(github, name, fake)
            patcher.start()
            self.addCleanup(patcher.stop)
        # What the worker would have been asked to do
        patcher = mock.patch.object(tasks.publish_blipp_theme, "delay")
        self.delay = patcher.start()
        self.addCleanup(patcher.stop)

        self.user = User.objects.create_user("it")
        models.Profile.objects.update(has_seen_consent=True)
        self.user.user_permissions.add(Permission.objects.get(codename="manage_blipp"))
        self.client.force_login(self.user)

    def upload(self, content, name="x.png"):
        return self.client.post(
            "/blipp/admin/files", {"file": SimpleUploadedFile(name, content)}
        )

    def save(self, name="fest", files=None, run=True, **extra):
        with self.captureOnCommitCallbacks(execute=True):
            resp = self.client.post(
                "/blipp/admin/themes",
                json.dumps(
                    {"name": name, "draft": {"v": 1}, "files": files or {}, **extra}
                ),
                content_type="application/json",
            )
        if run and resp.status_code == 201:
            tasks.publish_blipp_theme(*self.delay.call_args.args)
        return resp

    def themes(self, query=""):
        return self.client.get(f"/blipp/schedule{query}").json()["themes"]

    def test_from_upload_to_blipp(self):
        name = self.upload(PNG + b"1").json()["name"]
        self.assertEqual(self.github.names(), set())
        self.assertEqual(self.save(files={"/images/fest/a.png": name}).status_code, 201)
        self.assertEqual(self.github.names(), {name})

        self.assertEqual(self.themes(), [])
        expected = {
            "name": "fest",
            "draft": {"v": 1},
            "files": {"/images/fest/a.png": f"https://teman.example/x/{name}"},
        }
        self.assertEqual(self.themes("?theme=fest"), [expected])
        today = timezone.localdate()
        models.BlippThemeSchedule.objects.create(theme="fest", start=today, end=today)
        self.assertEqual(self.themes(), [expected])

    def test_locked_theme_follows_with_the_token(self):
        self.save()
        models.BlippConfiguration.objects.create(token="tok", theme_override="fest")
        resp = self.client.get("/blipp/schedule", HTTP_AUTHORIZATION="Token tok")
        self.assertEqual([t["name"] for t in resp.json()["themes"]], ["fest"])

    def test_waits_for_the_files_and_keeps_the_old_version(self):
        old = self.upload(PNG + b"old").json()["name"]
        self.save(files={"a": old})
        self.github.served = False
        new = self.upload(PNG + b"new").json()["name"]
        self.save(files={"a": new}, replace=True, run=False)
        with self.assertRaises(Retry):
            tasks.publish_blipp_theme.apply(self.delay.call_args.args, throw=True).get()
        self.assertIn(old, self.themes("?theme=fest")[0]["files"]["a"])
        overview = self.client.get("/blipp/admin").json()["themes"][0]
        self.assertEqual((overview["status"], overview["live"]), ("publishing", True))
        self.github.served = True
        tasks.publish_blipp_theme(*self.delay.call_args.args)
        self.assertIn(new, self.themes("?theme=fest")[0]["files"]["a"])

    def test_gives_up_when_the_files_never_show(self):
        self.github.served = False
        name = self.upload(PNG).json()["name"]
        self.save(files={"a": name}, run=False)
        task = tasks.publish_blipp_theme
        task.push_request(retries=task.max_retries)
        try:
            task.run(*self.delay.call_args.args)
        finally:
            task.pop_request()
        overview = self.client.get("/blipp/admin").json()["themes"][0]
        self.assertEqual((overview["status"], overview["live"]), ("failed", False))

    def test_an_outdated_job_does_nothing(self):
        self.save(run=False)
        first = self.delay.call_args.args
        self.save(replace=True, run=False)
        tasks.publish_blipp_theme(*first)
        self.assertIsNone(models.BlippTheme.objects.get().draft)

    def publish_while(self, change):
        """Run the job for a theme that changes while its files are checked."""
        name = self.upload(PNG).json()["name"]
        self.save(files={"a": name}, run=False)
        job = self.delay.call_args.args

        def is_live(*args):
            change(name)
            return True

        with mock.patch.object(github, "is_live", is_live):
            tasks.publish_blipp_theme(*job)

    def test_a_version_replaced_during_the_check_is_not_shown(self):
        self.publish_while(
            lambda name: self.save(
                draft={"v": 2}, files={"a": name}, replace=True, run=False
            )
        )
        self.assertIsNone(models.BlippTheme.objects.get().draft)
        tasks.publish_blipp_theme(*self.delay.call_args.args)
        self.assertEqual(self.themes("?theme=fest")[0]["draft"], {"v": 2})

    def test_a_theme_removed_during_the_check_stays_removed(self):
        self.publish_while(lambda name: models.BlippTheme.objects.all().delete())
        self.assertFalse(models.BlippTheme.objects.exists())

    def test_replacing_has_to_be_asked_for(self):
        self.save()
        self.assertEqual(self.save().status_code, 409)
        self.assertEqual(self.save(replace=True).status_code, 201)
        self.assertEqual(models.BlippTheme.objects.count(), 1)

    def test_same_file_is_stored_once(self):
        first, second = self.upload(PNG).json(), self.upload(PNG, "annan.png").json()
        self.assertEqual(first, second)
        self.assertEqual(models.BlippThemeFile.objects.count(), 1)
        # Sent again only as long as it is not committed
        self.assertEqual(len(self.github.blobs), 2)
        self.save(files={"a": first["name"]})
        self.upload(PNG)
        self.assertEqual(len(self.github.blobs), 2)

    def test_retries_when_somebody_else_commits(self):
        name = self.upload(PNG).json()["name"]
        self.github.conflicts = 2
        self.assertEqual(self.save(files={"a": name}).status_code, 201)
        self.assertEqual(self.github.names(), {name})

    def test_github_trouble_saves_nothing(self):
        name = self.upload(PNG).json()["name"]
        self.github.conflicts = 99
        self.assertEqual(self.save(files={"a": name}).status_code, 502)
        self.assertFalse(models.BlippTheme.objects.exists())
        self.assertFalse(models.BlippThemeFile.objects.get().committed)

    def test_delete_removes_only_files_nobody_else_uses(self):
        shared = self.upload(PNG + b"1").json()["name"]
        own = self.upload(PNG + b"2").json()["name"]
        self.save("a", {"x": shared, "y": own})
        self.save("b", {"x": shared})
        pk = models.BlippTheme.objects.get(name="a").pk
        resp = self.client.delete(f"/blipp/admin/themes/{pk}")
        self.assertEqual(resp.status_code, 204)
        self.assertEqual(self.github.names(), {shared})
        self.assertEqual(models.BlippThemeFile.objects.get().name, shared)

    def test_a_theme_in_use_cannot_be_deleted(self):
        self.save()
        url = f"/blipp/admin/themes/{models.BlippTheme.objects.get().pk}"
        today = timezone.localdate()
        entry = models.BlippThemeSchedule.objects.create(
            theme="fest", start=today, end=today
        )
        self.assertEqual(self.client.delete(url).status_code, 409)
        models.BlippThemeSchedule.objects.filter(pk=entry.pk).update(
            start=today - timedelta(days=2), end=today - timedelta(days=1)
        )
        config = models.BlippConfiguration.objects.create(
            token="tok", theme_override="fest"
        )
        self.assertEqual(self.client.delete(url).status_code, 409)
        config.delete()
        self.assertEqual(self.client.delete(url).status_code, 204)

    def test_file_types(self):
        for content, extension in (
            (PNG, "png"),
            (b"\xff\xd8\xff\xe0", "jpg"),
            (b"GIF89a", "gif"),
            (b"RIFF\0\0\0\0WEBP", "webp"),
            (b"RIFF\0\0\0\0WAVE", "wav"),
            (b"OggS", "ogg"),
            (b"ID3", "mp3"),
            (b"\xff\xfb\x90", "mp3"),
            (b"\0\0\0\x20ftypM4A ", "m4a"),
            (b'<?xml version="1.0"?>\n<svg xmlns="x">', None),
            ("\ufeff<svg>".encode("utf-16-le"), None),
            (b"\0\0\0\x20ftypheic", None),
            (b"<html><script>", None),
            (b"MZ", None),
            (b"", None),
        ):
            self.assertEqual(blipp._extension(content), extension, content)

    def test_bad_uploads_are_refused(self):
        self.assertEqual(self.upload(b"<html>", "x.png").status_code, 400)
        self.assertEqual(self.client.post("/blipp/admin/files").status_code, 400)
        with mock.patch.object(blipp, "MAX_FILE_SIZE", 10):
            self.assertEqual(self.upload(PNG + b"123").status_code, 400)
        self.assertEqual(self.github.blobs, {})

    def test_images_the_blipp_cannot_handle_are_refused(self):
        for kind in ("PNG", "JPEG", "GIF", "WEBP"):
            self.assertEqual(self.upload(picture(kind)).status_code, 201, kind)
        self.assertEqual(self.upload(picture("GIF", frames=20)).status_code, 201)
        stored = len(self.github.blobs)
        for content in (
            picture(size=(4097, 1)),
            picture("GIF", size=(12000, 12000)),
            picture("GIF", frames=501),
            PNG[:20],
            b"GIF89a",
        ):
            resp = self.upload(content)
            self.assertEqual(resp.status_code, 400)
            self.assertIn("message", resp.json())
        with mock.patch.object(blipp, "MAX_ANIMATION_PIXELS", 70):
            self.assertEqual(self.upload(picture("GIF", frames=20)).status_code, 400)
        self.assertEqual(len(self.github.blobs), stored)

    def test_text_the_database_cannot_store_is_refused(self):
        name = self.upload(PNG).json()["name"]
        for text in (
            '"\\u0000"',
            '"\\ud800"',
            "NaN",
            "1e999",
            "[" * 100_000 + "]" * 100_000,
        ):
            resp = self.client.post(
                "/blipp/admin/themes",
                '{"name": "x", "files": {"a": "%s"}, "draft": {"x": %s}}'
                % (name, text),
                content_type="application/json",
            )
            self.assertEqual(resp.status_code, 400, text[:20])
        self.assertEqual(self.github.names(), set())
        self.assertEqual(self.themes("?theme=%00"), [])
        self.assertEqual(self.themes("?theme=" + "x" * 5000), [])

    def test_error_reports_leave_out_variables(self):
        self.assertFalse(settings.ROLLBAR["locals"]["enabled"])

    def test_bad_themes_are_refused(self):
        name = self.upload(PNG).json()["name"]
        self.assertEqual(self.save(name=" ").status_code, 400)
        self.assertEqual(self.save(name="x" * 65).status_code, 400)
        self.assertEqual(self.save(draft="x").status_code, 400)
        self.assertEqual(self.save(draft={"x": "x" * 200_000}).status_code, 400)
        self.assertEqual(self.save(files={"a": "finns-inte.png"}).status_code, 400)
        self.assertEqual(self.save(files={"a": 5}).status_code, 400)
        with mock.patch.object(blipp, "MAX_THEME_SIZE", 3):
            self.assertEqual(self.save(files={"a": name}).status_code, 400)
        self.assertFalse(models.BlippTheme.objects.exists())

    def test_themes_the_blipp_cannot_show_are_refused(self):
        for draft in (
            {"main": 5},
            {"main": {"title": {"a": 1}}},
            {"main": {"invertGithub": "ja"}},
            {"success": {"images": "x"}},
            {"success": {"images": [5]}},
            {"success": {"images": [{"kind": "text", "value": 5}]}},
            {"success": {"images": [{"kind": "text", "value": "x"}] * 101}},
            {"error": {"sounds": [{}]}},
            {"snowfall": {"count": -1}},
            {"snowfall": {"count": 301}},
            {"snowfall": {"count": True}},
            {"snowfall": {"speed": 0}},
            {"snowfall": {"size": float("nan")}},
        ):
            self.assertEqual(self.save(draft=draft).status_code, 400, draft)
        self.assertFalse(models.BlippTheme.objects.exists())

    def test_backgrounds(self):
        files = {"/images/x/å 1.png": self.upload(PNG).json()["name"]}
        for css, status in (
            ("none", 201),
            ("linear-gradient(180deg, #fff 0%, rgba(0, 0, 0, 0.5) 100%)", 201),
            ("radial-gradient(circle, #ffffff 0%, #000000 100%)", 201),
            ("url(/images/x/å 1.png)", 201),
            ("linear-gradient(0deg, red, blue), url('/images/x/å 1.png')", 201),
            ("url(/images/x/annan.png)", 400),
            ("url(https://evil.example/x.png)", 400),
            ("url(//evil.example/x.png)", 400),
            ("url('/\t/evil.example/x.png')", 400),
            ("url(/images/x/å 1.png), url(https://evil.example/x.png)", 400),
            ('image-set("https://evil.example/x.png" 1x)', 400),
            ("\\75rl(https://evil.example/x.png)", 400),
            ("var(--x)", 400),
        ):
            draft = {"main": {"backgroundImage": css}}
            resp = self.save(draft=draft, files=files, replace=True)
            self.assertEqual(resp.status_code, status, css)

    def test_a_theme_can_only_use_its_own_files(self):
        name = self.upload(PNG).json()["name"]
        for path, status in (("/a.png", 201), ("https://evil.example/a.png", 400)):
            image = {"kind": "asset", "path": path, "size": 1.5}
            for draft in (
                {"success": {"images": [image]}},
                {"error": {"sounds": [path]}},
                {"snowfall": {"enabled": True, "content": [image]}},
            ):
                resp = self.save(draft=draft, files={"/a.png": name}, replace=True)
                self.assertEqual(resp.status_code, status, draft)

    def test_needs_the_permission_and_a_token(self):
        self.save()
        pk = models.BlippTheme.objects.get().pk
        with override_settings(BLIPP_THEMES_TOKEN=""):
            self.assertEqual(self.upload(PNG).status_code, 503)
            self.assertFalse(self.client.get("/blipp/admin").json()["uploads"])
        self.user.user_permissions.clear()
        self.assertEqual(self.upload(PNG).status_code, 403)
        self.assertEqual(self.save(name="ny").status_code, 403)
        url = f"/blipp/admin/themes/{pk}"
        self.assertEqual(self.client.delete(url).status_code, 403)
        self.client.logout()
        self.assertEqual(self.upload(PNG).status_code, 401)
