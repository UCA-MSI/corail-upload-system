import hashlib
import io
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from django.contrib.admin.sites import site as admin_site
from django.contrib.auth.models import User
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import CommandError, call_command
from django.http import HttpResponse
from django.test import (
    SimpleTestCase, TestCase, TransactionTestCase, override_settings,
)
from PIL import Image
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from .models import DiveSite, UploadImageModel, UserDiveSite
from .site_conflicts import find_depth_conflict
from .thumbnails import ThumbnailError, make_thumbnail


def _make_test_image() -> SimpleUploadedFile:
    buffer = io.BytesIO()
    Image.new("RGB", (1, 1)).save(buffer, format="JPEG")
    buffer.seek(0)
    return SimpleUploadedFile("dive.jpg", buffer.read(), content_type="image/jpeg")


class DiveSiteModelTests(TestCase):
    def test_country_defaults_to_indonesia(self) -> None:
        site = DiveSite.objects.create(name="Blue Hole")
        self.assertEqual(site.country, "Indonesia")

    def test_region_is_optional(self) -> None:
        site = DiveSite.objects.create(name="Blue Hole")
        self.assertEqual(site.region, "")


class ProfileDiveSiteCreationTests(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(username="diver", password="secret123")
        self.client.force_login(self.user)

    def test_add_dive_site_creates_site_with_country_and_region(self) -> None:
        self.client.post("/profile/", {
            "action": "add_dive_site",
            "new_site_name": "Manta Point",
            "new_site_id": "60.1",
            "new_site_country": "Indonesia",
            "new_site_region": "Bali / Nusa Penida",
            "depth": "18.5",
        })
        site = DiveSite.objects.get(name="Manta Point")
        self.assertEqual(site.country, "Indonesia")
        self.assertEqual(site.region, "Bali / Nusa Penida")
        self.assertTrue(
            UserDiveSite.objects.filter(user=self.user, dive_site=site).exists()
        )

    def test_add_dive_site_defaults_country_when_blank(self) -> None:
        self.client.post("/profile/", {
            "action": "add_dive_site",
            "new_site_name": "Coral Garden",
            "new_site_id": "61.1",
            "new_site_region": "Raja Ampat / Misool - Marine Protected Area",
        })
        site = DiveSite.objects.get(name="Coral Garden")
        self.assertEqual(site.country, "Indonesia")


class ProfilePasswordChangeTests(TestCase):
    OLD = "secret123!"
    NEW = "Coral-Reef-2026"

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="diver", password=self.OLD)
        self.client.force_login(self.user)

    def _change(self, old: str, new1: str, new2: str) -> HttpResponse:
        return self.client.post("/profile/", {
            "action": "change_password",
            "old_password": old,
            "new_password1": new1,
            "new_password2": new2,
        }, follow=True)

    def test_change_password_updates_and_keeps_session(self) -> None:
        response = self._change(self.OLD, self.NEW, self.NEW)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(self.NEW))
        self.assertContains(response, "Password changed.")
        self.assertEqual(self.client.get("/profile/").status_code, 200)

    def test_wrong_current_password_is_rejected(self) -> None:
        response = self._change("wrong", self.NEW, self.NEW)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(self.OLD))
        self.assertContains(response, "old password was entered incorrectly")

    def test_mismatched_new_passwords_are_rejected(self) -> None:
        response = self._change(self.OLD, self.NEW, "something-else-1")
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(self.OLD))
        self.assertContains(response, "didn")

    def test_weak_new_password_is_rejected(self) -> None:
        self._change(self.OLD, "1234", "1234")
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(self.OLD))

    def test_superuser_can_change_password(self) -> None:
        admin = User.objects.create_superuser(username="boss", password=self.OLD)
        self.client.force_login(admin)
        self._change(self.OLD, self.NEW, self.NEW)
        admin.refresh_from_db()
        self.assertTrue(admin.check_password(self.NEW))

    def test_anonymous_user_is_redirected_to_login(self) -> None:
        self.client.logout()
        response = self.client.post("/profile/", {"action": "change_password"})
        self.assertRedirects(
            response, "/login/?next=/profile/", fetch_redirect_response=False
        )


class UploadPageDiveSiteSelectionTests(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(username="diver", password="secret123")
        self.client.force_login(self.user)
        self.site = DiveSite.objects.create(
            name="Manta Point", region="Bali / Nusa Penida", site_id="60.1"
        )

    def test_upload_page_lists_existing_sites_only(self) -> None:
        response = self.client.get("/upload/")
        self.assertContains(response, "Manta Point")
        self.assertNotContains(response, "new_site_name")

    def test_upload_page_hides_sites_without_site_id(self) -> None:
        DiveSite.objects.create(name="Legacy Kwawi")
        response = self.client.get("/upload/")
        self.assertNotContains(response, "Legacy Kwawi")
        self.assertContains(response, "Kwawi (13.1)")

    def test_upload_does_not_create_new_dive_site(self) -> None:
        site_count_before = DiveSite.objects.count()
        self.client.post("/upload/", {
            "new_site_name": "Should Not Be Created",
            "new_site_region": "Nowhere",
        })
        self.assertEqual(DiveSite.objects.count(), site_count_before)
        self.assertFalse(
            DiveSite.objects.filter(name="Should Not Be Created").exists()
        )


class UploadDivingDateValidationTests(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(username="diver", password="secret123")
        self.client.force_login(self.user)

    def test_upload_without_diving_date_is_rejected(self) -> None:
        response = self.client.post("/upload/", {"images": [_make_test_image()]})
        self.assertContains(response, "Please enter the diving date")
        self.assertEqual(UploadImageModel.objects.count(), 0)

    def test_upload_with_diving_date_succeeds(self) -> None:
        self.client.post("/upload/", {
            "images": [_make_test_image()],
            "diving_date": "2026-07-30",
        })
        image = UploadImageModel.objects.get()
        self.assertEqual(str(image.diving_date), "2026-07-30")

    def test_upload_stores_dive_time(self) -> None:
        self.client.post("/upload/", {
            "images": [_make_test_image()],
            "diving_date": "2026-07-30",
            "dive_time": "morning",
        })
        image = UploadImageModel.objects.get()
        self.assertEqual(image.dive_time, "morning")

    def test_dive_time_is_optional(self) -> None:
        self.client.post("/upload/", {
            "images": [_make_test_image()],
            "diving_date": "2026-07-30",
        })
        image = UploadImageModel.objects.get()
        self.assertEqual(image.dive_time, "")


class BatchedUploadTests(TestCase):
    BATCH_HEADERS = {"HTTP_X_UPLOAD_BATCH": "1"}
    SESSION_ID = "6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6b"

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="diver", password="secret123")
        self.client.force_login(self.user)

    def _post_batch(self, **fields: str) -> HttpResponse:
        data = {
            "images": [_make_test_image()],
            "diving_date": "2026-07-30",
            "session_id": self.SESSION_ID,
            **fields,
        }
        return self.client.post("/upload/", data, **self.BATCH_HEADERS)

    def test_batches_share_one_session(self) -> None:
        self._post_batch()
        response = self._post_batch(final="1")
        self.assertEqual(response.json(), {"uploaded": 1})
        session_ids = set(UploadImageModel.objects.values_list("session_id", flat=True))
        self.assertEqual({str(s) for s in session_ids}, {self.SESSION_ID})

    def test_final_batch_flashes_total_count(self) -> None:
        self._post_batch()
        self._post_batch(final="1")
        response = self.client.get("/upload/")
        self.assertContains(response, "2 images uploaded successfully!")

    def test_non_final_batch_does_not_flash(self) -> None:
        self._post_batch()
        response = self.client.get("/upload/")
        self.assertNotContains(response, "uploaded successfully")

    def test_invalid_session_id_is_rejected(self) -> None:
        response = self._post_batch(session_id="not-a-uuid")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json(), {"error": "Invalid upload session"})
        self.assertEqual(UploadImageModel.objects.count(), 0)

    def test_missing_diving_date_returns_json_error(self) -> None:
        response = self._post_batch(diving_date="")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json(), {"error": "Please enter the diving date"})

    def test_batch_without_images_returns_json_error(self) -> None:
        response = self.client.post("/upload/", {
            "diving_date": "2026-07-30", "session_id": self.SESSION_ID,
        }, **self.BATCH_HEADERS)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json(), {"error": "Please select at least one image"}
        )

    def test_plain_post_without_session_id_still_redirects(self) -> None:
        response = self.client.post("/upload/", {
            "images": [_make_test_image()], "diving_date": "2026-07-30",
        })
        self.assertRedirects(response, "/upload/", fetch_redirect_response=False)
        self.assertEqual(UploadImageModel.objects.count(), 1)


class ReferenceDiveSiteTests(TestCase):
    def test_all_reference_sites_are_imported(self) -> None:
        self.assertEqual(DiveSite.objects.filter(source_version="0.3.0").count(), 34)

    def test_reference_site_keeps_coraldb_values(self) -> None:
        site = DiveSite.objects.get(site_id="13.2")
        self.assertEqual(site.name, "Kwawi (13.2)")
        self.assertEqual(site.region, "Papua Barat / Manokwari")
        self.assertEqual(site.depth, 10)
        self.assertEqual(str(site.latitude), "-0.8762100000")

    def test_reference_sites_are_read_only_in_admin(self) -> None:
        admin_user = User.objects.create_superuser("admin", password="secret123")
        request = type("Request", (), {"user": admin_user})()
        model_admin = admin_site._registry[DiveSite]
        site = DiveSite.objects.get(site_id="13.1")
        self.assertFalse(model_admin.has_change_permission(request, site))
        self.assertFalse(model_admin.has_delete_permission(request, site))

    def test_user_sites_stay_editable_in_admin(self) -> None:
        admin_user = User.objects.create_superuser("admin", password="secret123")
        request = type("Request", (), {"user": admin_user})()
        model_admin = admin_site._registry[DiveSite]
        site = DiveSite.objects.create(name="Manta Point", site_id="60.1")
        self.assertTrue(model_admin.has_change_permission(request, site))


class DepthConflictTests(TestCase):
    def _conflict(self, site_id: str, category: str, custom: str = "") -> str | None:
        return find_depth_conflict(
            DiveSite.objects.get(site_id=site_id), category, custom
        )

    def test_matching_depth_has_no_conflict(self) -> None:
        self.assertIsNone(self._conflict("13.1", "5m"))
        self.assertIsNone(self._conflict("13.1", "0_5m"))

    def test_blank_depth_has_no_conflict(self) -> None:
        self.assertIsNone(self._conflict("13.1", ""))

    def test_mismatch_suggests_sibling_at_entered_depth(self) -> None:
        conflict = self._conflict("13.1", "10m")
        self.assertIn("Kwawi (13.1) is at 5 m", conflict)
        self.assertIn("Did you mean Kwawi (13.2)?", conflict)

    def test_suggestions_skip_siblings_at_other_depths(self) -> None:
        conflict = self._conflict("1.3", "10m")
        self.assertIn("Did you mean Kalig House Reef (1.2)?", conflict)
        self.assertNotIn("(1.1)", conflict)

    def test_mismatch_without_sibling_invites_new_site_id(self) -> None:
        conflict = self._conflict("2.1", "5m")
        self.assertIn("create a new site id", conflict)

    def test_greater_than_ten_metres_conflicts_with_ten_metre_site(self) -> None:
        self.assertIn("create a new site id", self._conflict("13.2", "gt_10m"))

    def test_custom_depth_within_tolerance_matches(self) -> None:
        self.assertIsNone(self._conflict("13.2", "custom", "10.5"))

    def test_custom_depth_outside_tolerance_conflicts(self) -> None:
        conflict = self._conflict("13.2", "custom", "5")
        self.assertIn("Did you mean Kwawi (13.1)?", conflict)

    def test_unparseable_custom_depth_has_no_conflict(self) -> None:
        self.assertIsNone(self._conflict("13.2", "custom", "abc"))

    def test_site_without_depth_never_conflicts(self) -> None:
        site = DiveSite.objects.create(name="Manta Point", site_id="60.1")
        self.assertIsNone(find_depth_conflict(site, "10m", ""))


class UploadSiteEnforcementTests(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(username="diver", password="secret123")
        self.client.force_login(self.user)
        self.kwawi_5m = DiveSite.objects.get(site_id="13.1")

    def _upload(self, site: DiveSite, depth_category: str, **headers: str):
        return self.client.post("/upload/", {
            "images": [_make_test_image()],
            "diving_date": "2026-07-30",
            "dive_site_id": site.id,
            "depth_category": depth_category,
        }, **headers)

    def test_upload_with_matching_depth_succeeds(self) -> None:
        self._upload(self.kwawi_5m, "5m")
        self.assertEqual(UploadImageModel.objects.get().dive_site, self.kwawi_5m)

    def test_depth_conflict_blocks_upload(self) -> None:
        response = self._upload(self.kwawi_5m, "10m")
        self.assertContains(response, "Did you mean Kwawi (13.2)?")
        self.assertEqual(UploadImageModel.objects.count(), 0)

    def test_depth_conflict_returns_json_error_for_batches(self) -> None:
        response = self._upload(self.kwawi_5m, "10m", HTTP_X_UPLOAD_BATCH="1")
        self.assertEqual(response.status_code, 400)
        self.assertIn("Did you mean Kwawi (13.2)?", response.json()["error"])

    def test_site_without_site_id_is_rejected(self) -> None:
        legacy = DiveSite.objects.create(name="Legacy Kwawi")
        response = self._upload(legacy, "5m")
        self.assertContains(response, "Please select a registered site id")
        self.assertEqual(UploadImageModel.objects.count(), 0)

    def test_unknown_site_is_rejected(self) -> None:
        response = self.client.post("/upload/", {
            "images": [_make_test_image()],
            "diving_date": "2026-07-30",
            "dive_site_id": "999999",
        })
        self.assertContains(response, "Please select a registered site id")


class ProfileNewSiteIdTests(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(username="diver", password="secret123")
        self.client.force_login(self.user)

    def _add_site(self, name: str, site_id: str, depth: str = "") -> None:
        self.client.post("/profile/", {
            "action": "add_dive_site",
            "new_site_name": name,
            "new_site_id": site_id,
            "new_site_region": "Papua Barat / Manokwari",
            "depth": depth,
        })

    def _error_messages(self) -> list[str]:
        response = self.client.get("/profile/")
        return [str(m) for m in response.context["messages"]]

    def test_new_site_stores_site_id_and_depth(self) -> None:
        self._add_site("Kwawi deep", "13.3", "18")
        site = DiveSite.objects.get(site_id="13.3")
        self.assertEqual(site.depth, 18)
        self.assertFalse(site.is_reference)
        self.assertEqual(site.created_by, self.user)

    def test_new_site_requires_valid_site_id(self) -> None:
        self._add_site("Kwawi deep", "deep")
        self.assertFalse(DiveSite.objects.filter(name="Kwawi deep").exists())
        self.assertIn("Please enter a site id like 13.3", self._error_messages()[0])

    def test_existing_site_id_is_rejected_and_left_unchanged(self) -> None:
        self._add_site("Not Kwawi", "13.1", "30")
        site = DiveSite.objects.get(site_id="13.1")
        self.assertEqual(site.name, "Kwawi (13.1)")
        self.assertEqual(site.depth, 5)
        self.assertIn("already registered as Kwawi (13.1)", self._error_messages()[0])

    def test_existing_name_is_rejected(self) -> None:
        self._add_site("Kwawi (13.1)", "13.3")
        self.assertFalse(DiveSite.objects.filter(site_id="13.3").exists())

    def test_profile_prefills_suggested_site_id(self) -> None:
        response = self.client.get("/profile/?new_site_id=13.3&depth=18")
        self.assertContains(response, 'value="13.3"')
        self.assertContains(response, 'value="18"')


EXIF_ORIENTATION = 0x0112
EXIF_MAKE = 0x010F


def _make_photo(
    size: tuple[int, int] = (1200, 800),
    fmt: str = "JPEG",
    mode: str = "RGB",
    name: str = "dive.jpg",
    exif: dict[int, object] | None = None,
) -> SimpleUploadedFile:
    """A photo of the given size and format, optionally with EXIF tags."""
    buffer = io.BytesIO()
    image_exif = Image.Exif()
    image_exif.update(exif or {})
    Image.new(mode, size, "blue").save(buffer, format=fmt, exif=image_exif)
    return SimpleUploadedFile(name, buffer.getvalue())


def _open(file) -> Image.Image:
    """Open a stored or generated image file with Pillow."""
    file.open("rb")
    return Image.open(io.BytesIO(file.read()))


class TempMediaTestCase(TestCase):
    """Store uploaded files in a throwaway MEDIA_ROOT."""

    def setUp(self) -> None:
        media_root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(override_settings(MEDIA_ROOT=media_root))
        self.media_root = Path(media_root)
        self.user = User.objects.create_user(username="diver", password="secret123")
        self.client.force_login(self.user)


class MakeThumbnailTests(SimpleTestCase):
    def test_thumbnail_fits_within_400px(self) -> None:
        thumbnail = make_thumbnail(_make_photo((1200, 800)), "dive.jpg")
        self.assertEqual(_open(thumbnail).size, (400, 267))

    def test_small_image_is_not_upscaled(self) -> None:
        thumbnail = make_thumbnail(_make_photo((100, 50)), "dive.jpg")
        self.assertEqual(_open(thumbnail).size, (100, 50))

    def test_exif_orientation_is_applied(self) -> None:
        photo = _make_photo((600, 300), exif={EXIF_ORIENTATION: 6})
        self.assertEqual(_open(make_thumbnail(photo, "dive.jpg")).size, (200, 400))

    def test_exif_metadata_is_stripped(self) -> None:
        photo = _make_photo(exif={EXIF_MAKE: "TestCam", EXIF_ORIENTATION: 1})
        self.assertEqual(dict(_open(make_thumbnail(photo, "dive.jpg")).getexif()), {})

    def test_png_with_alpha_becomes_jpeg(self) -> None:
        photo = _make_photo(fmt="PNG", mode="RGBA", name="dive.png")
        thumbnail = make_thumbnail(photo, "dive.png")
        self.assertEqual(thumbnail.name, "dive.jpg")
        self.assertEqual(_open(thumbnail).format, "JPEG")

    def test_heic_is_supported(self) -> None:
        photo = _make_photo(fmt="HEIF", name="dive.heic")
        self.assertEqual(_open(make_thumbnail(photo, "dive.heic")).size, (400, 267))

    def test_unreadable_file_raises_with_file_name(self) -> None:
        raw = SimpleUploadedFile("IMG_001.CR2", b"not an image")
        with self.assertRaisesMessage(ThumbnailError, "Could not read IMG_001.CR2"):
            make_thumbnail(raw, "folder/IMG_001.CR2")

    def test_file_position_is_reset_for_saving_the_original(self) -> None:
        photo = _make_photo()
        make_thumbnail(photo, "dive.jpg")
        self.assertEqual(photo.tell(), 0)


class UploadThumbnailTests(TempMediaTestCase):
    SESSION_ID = "6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6b"

    def _post(self, *images: SimpleUploadedFile) -> HttpResponse:
        return self.client.post("/upload/", {
            "images": list(images),
            "diving_date": "2026-07-30",
            "session_id": self.SESSION_ID,
        }, HTTP_X_UPLOAD_BATCH="1")

    def test_upload_stores_original_and_thumbnail(self) -> None:
        photo = _make_photo()
        original_bytes = photo.read()
        photo.seek(0)
        self._post(photo)
        upload = UploadImageModel.objects.get()
        original_dir = f"originals/{self.SESSION_ID}/"
        self.assertTrue(upload.original.name.startswith(original_dir))
        upload.original.open("rb")
        self.assertEqual(upload.original.read(), original_bytes)
        self.assertTrue(upload.image.name.startswith("thumbnails/"))
        self.assertEqual(_open(upload.image).size, (400, 267))

    def test_unreadable_file_rejects_the_whole_batch(self) -> None:
        response = self._post(_make_photo(), SimpleUploadedFile("bad.jpg", b"junk"))
        self.assertEqual(response.status_code, 400)
        self.assertIn("Could not read bad.jpg", response.json()["error"])
        self.assertEqual(UploadImageModel.objects.count(), 0)
        self.assertEqual(list(self.media_root.rglob("*.*")), [])

    def test_delete_removes_original_and_thumbnail(self) -> None:
        self._post(_make_photo())
        upload = UploadImageModel.objects.get()
        files = [Path(upload.image.path), Path(upload.original.path)]
        self.client.post(f"/upload/delete/{upload.id}/")
        self.assertEqual(UploadImageModel.objects.count(), 0)
        self.assertFalse(any(path.exists() for path in files))


class BackfillThumbnailsTests(TempMediaTestCase):
    def _legacy_upload(self, name: str, content: bytes | None) -> UploadImageModel:
        """An upload made before thumbnails existed: `image` holds the original."""
        if content is not None:
            default_storage.save(name, io.BytesIO(content))
        return UploadImageModel.objects.create(
            user=self.user, image=name, diving_date="2026-07-30"
        )

    def _run(self) -> tuple[str, str]:
        out, err = io.StringIO(), io.StringIO()
        call_command("backfill_thumbnails", stdout=out, stderr=err)
        return out.getvalue(), err.getvalue()

    def test_current_file_becomes_original_and_image_a_thumbnail(self) -> None:
        upload = self._legacy_upload("images/old.jpg", _make_photo().read())
        out, _ = self._run()
        upload.refresh_from_db()
        self.assertEqual(upload.original.name, "images/old.jpg")
        self.assertTrue(upload.image.name.startswith("thumbnails/"))
        self.assertEqual(_open(upload.image).size, (400, 267))
        self.assertIn("1 backfilled, 0 failed", out)

    def test_second_run_does_nothing(self) -> None:
        self._legacy_upload("images/old.jpg", _make_photo().read())
        self._run()
        out, _ = self._run()
        self.assertIn("0 backfilled, 0 failed", out)

    def test_missing_or_unreadable_files_are_reported_and_skipped(self) -> None:
        missing = self._legacy_upload("images/missing.jpg", None)
        self._legacy_upload("images/bad.jpg", b"junk")
        self._legacy_upload("images/old.jpg", _make_photo().read())
        out, err = self._run()
        self.assertIn("1 backfilled, 2 failed", out)
        self.assertIn(f"Upload {missing.id} (images/missing.jpg)", err)
        missing.refresh_from_db()
        self.assertEqual(missing.original.name, "")


class DeleteUserUploadsTests(TempMediaTestCase):
    def _upload(self, user: User, name: str) -> UploadImageModel:
        """An upload whose thumbnail and original both exist on disk."""
        image = default_storage.save(f"thumbnails/{name}", io.BytesIO(b"thumb"))
        original = default_storage.save(f"originals/{name}", io.BytesIO(b"full"))
        return UploadImageModel.objects.create(
            user=user, image=image, original=original, diving_date="2026-07-30"
        )

    def _run(self, *args: str) -> str:
        out = io.StringIO()
        call_command("delete_user_uploads", *args, stdout=out)
        return out.getvalue()

    def test_deletes_only_that_users_uploads_and_files(self) -> None:
        other = User.objects.create_user(username="other", password="secret123")
        mine = [self._upload(self.user, "a.jpg"), self._upload(self.user, "b.jpg")]
        theirs = self._upload(other, "c.jpg")
        out = self._run("diver")
        self.assertIn("Deleted 2 uploads of diver", out)
        self.assertEqual(list(UploadImageModel.objects.all()), [theirs])
        for upload in mine:
            self.assertFalse(default_storage.exists(upload.image.name))
            self.assertFalse(default_storage.exists(upload.original.name))
        self.assertTrue(default_storage.exists(theirs.image.name))
        self.assertTrue(default_storage.exists(theirs.original.name))

    def test_dry_run_deletes_nothing(self) -> None:
        upload = self._upload(self.user, "a.jpg")
        out = self._run("diver", "--dry-run")
        self.assertIn("Would delete 1 uploads of diver", out)
        self.assertTrue(UploadImageModel.objects.filter(pk=upload.pk).exists())
        self.assertTrue(default_storage.exists(upload.image.name))

    def test_missing_or_empty_files_do_not_block_deletion(self) -> None:
        UploadImageModel.objects.create(
            user=self.user, image="thumbnails/gone.jpg", diving_date="2026-07-30"
        )
        self.assertIn("Deleted 1 uploads of diver", self._run("diver"))
        self.assertFalse(UploadImageModel.objects.exists())

    def test_unknown_user_is_an_error(self) -> None:
        with self.assertRaisesMessage(CommandError, "No user named 'nobody'"):
            self._run("nobody")


class ThumbnailServingTests(TempMediaTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.upload = self._upload(self.user, b"thumb-bytes")

    def _upload(self, user: User, content: bytes | None) -> UploadImageModel:
        """An upload whose thumbnail holds `content`, or is missing if None."""
        if content is None:
            name = "thumbnails/missing.jpg"
        else:
            name = default_storage.save("thumbnails/dive.jpg", io.BytesIO(content))
        return UploadImageModel.objects.create(
            user=user, image=name, diving_date="2026-07-30"
        )

    def _get(self, upload: UploadImageModel) -> HttpResponse:
        return self.client.get(f"/upload/thumbnail/{upload.id}/")

    def test_owner_gets_the_thumbnail_privately_cached(self) -> None:
        response = self._get(self.upload)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(b"".join(response.streaming_content), b"thumb-bytes")
        self.assertEqual(response["Content-Type"], "image/jpeg")
        self.assertIn("private", response["Cache-Control"])

    def test_other_users_get_404(self) -> None:
        other = User.objects.create_user(username="other", password="secret123")
        self.client.force_login(other)
        self.assertEqual(self._get(self.upload).status_code, 404)

    def test_staff_can_see_every_thumbnail(self) -> None:
        admin = User.objects.create_user(
            username="admin", password="secret123", is_staff=True
        )
        self.client.force_login(admin)
        self.assertEqual(self._get(self.upload).status_code, 200)

    def test_anonymous_is_sent_to_login(self) -> None:
        self.client.logout()
        response = self._get(self.upload)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].startswith("/login/"))

    def test_missing_file_is_404(self) -> None:
        self.assertEqual(self._get(self._upload(self.user, None)).status_code, 404)

    def test_session_page_links_the_protected_url(self) -> None:
        response = self.client.get(f"/upload/session/{self.upload.session_id}/")
        self.assertContains(response, f'src="/upload/thumbnail/{self.upload.id}/"')
        self.assertNotContains(response, "/media/")

    def test_session_page_asks_before_deleting_a_picture(self) -> None:
        response = self.client.get(f"/upload/session/{self.upload.session_id}/")
        self.assertContains(
            response, "return confirm('Delete this picture? This cannot be undone.');"
        )


class BackupApiTests(TempMediaTestCase):
    """The pull API used to copy the DB and originals to Azzurra."""

    def setUp(self) -> None:
        super().setUp()
        staff = User.objects.create_user(
            username="service", password="secret123", is_staff=True
        )
        self.api = APIClient()
        token = Token.objects.create(user=staff)
        self.api.credentials(HTTP_AUTHORIZATION=f"Token {token}")

    def _upload(self, original: bytes | None = b"full-res") -> UploadImageModel:
        """An upload with an original on disk (missing if None, absent if b'')."""
        name = ""
        if original:
            name = default_storage.save("originals/s/dive.jpg", io.BytesIO(original))
        elif original is None:
            name = "originals/s/missing.jpg"
        return UploadImageModel.objects.create(
            user=self.user, image="thumbnails/t.jpg", original=name,
            diving_date="2026-07-30", depth_category="10m",
        )

    def test_requires_a_staff_token(self) -> None:
        anonymous = APIClient()
        self.assertEqual(anonymous.get("/api/backup/status/").status_code, 401)
        uploader = APIClient()
        token = Token.objects.create(user=self.user)
        uploader.credentials(HTTP_AUTHORIZATION=f"Token {token}")
        self.assertEqual(uploader.get("/api/backup/db/").status_code, 403)

    def test_manifest_lists_only_pending_originals_with_metadata(self) -> None:
        pending = self._upload()
        self._upload(original=b"")
        missing = self._upload(original=None)
        entries = self.api.get("/api/backup/originals/").json()
        self.assertEqual([e["id"] for e in entries], [pending.id, missing.id])
        self.assertEqual(entries[0]["size"], len(b"full-res"))
        self.assertEqual(entries[0]["filename"], "dive.jpg")
        self.assertEqual(entries[0]["depth_category"], "10m")
        self.assertIsNone(entries[1]["size"])

    def test_download_returns_the_original(self) -> None:
        upload = self._upload()
        response = self.api.get(f"/api/backup/originals/{upload.id}/")
        self.assertEqual(b"".join(response.streaming_content), b"full-res")

    def test_download_of_missing_or_pulled_original_is_404(self) -> None:
        for upload in (self._upload(original=None), self._upload(original=b"")):
            response = self.api.get(f"/api/backup/originals/{upload.id}/")
            self.assertEqual(response.status_code, 404)

    def _ack(self, upload: UploadImageModel, sha256: str) -> HttpResponse:
        url = f"/api/backup/originals/{upload.id}/ack/"
        return self.api.post(url, {"sha256": sha256}, format="json")

    def test_ack_with_matching_sha_deletes_the_original(self) -> None:
        upload = self._upload()
        path = Path(upload.original.path)
        response = self._ack(upload, hashlib.sha256(b"full-res").hexdigest())
        self.assertEqual(response.json(), {"deleted": upload.id})
        upload.refresh_from_db()
        self.assertEqual(upload.original.name, "")
        self.assertFalse(path.exists())
        self.assertEqual(self._ack(upload, "anything").status_code, 404)

    def test_ack_with_wrong_or_no_sha_keeps_the_original(self) -> None:
        upload = self._upload()
        self.assertEqual(self._ack(upload, "0" * 64).status_code, 409)
        self.assertEqual(self._ack(upload, "").status_code, 400)
        upload.refresh_from_db()
        self.assertTrue(default_storage.exists(upload.original.name))

    def test_status_reports_the_backlog(self) -> None:
        self.assertEqual(
            self.api.get("/api/backup/status/").json(),
            {"pending": 0, "oldest_uploaded_at": None},
        )
        first = self._upload()
        self._upload()
        body = self.api.get("/api/backup/status/").json()
        self.assertEqual(body["pending"], 2)
        oldest = body["oldest_uploaded_at"][:19]
        self.assertEqual(oldest, first.uploaded_at.isoformat()[:19])


class BackupDbSnapshotTests(TransactionTestCase):
    """Outside TestCase's open transaction, which SQLite's backup would wait on."""

    def test_snapshot_is_a_sqlite_copy_of_the_live_db(self) -> None:
        staff = User.objects.create_user(username="service", is_staff=True)
        api = APIClient()
        token = Token.objects.create(user=staff)
        api.credentials(HTTP_AUTHORIZATION=f"Token {token}")
        response = api.get("/api/backup/db/")
        self.assertIn("attachment", response["Content-Disposition"])
        with tempfile.NamedTemporaryFile(suffix=".sqlite3") as copy:
            copy.write(b"".join(response.streaming_content))
            copy.flush()
            with closing(sqlite3.connect(copy.name)) as db:
                rows = db.execute("SELECT username FROM auth_user").fetchall()
        self.assertEqual(rows, [("service",)])
