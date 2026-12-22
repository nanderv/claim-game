import io
import os
from unittest import mock

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase, override_settings
from PIL import Image

from game.models import Game, Team
from game.testing import game_url
from game.tests import open_now
from maps.models import Map
from uploads.images import MAX_SIDE, THUMB_SIDE, NotAPhoto, shrink, shrink_upload
from uploads.models import Photo
from uploads.testing import MediaFolderMixin, image_bytes, uploaded_photo


class ShrinkTests(SimpleTestCase):
    def test_large_photo_is_shrunk_to_a_jpeg_and_a_thumbnail(self):
        shrunk = shrink(io.BytesIO(image_bytes(4000, 3000)))
        self.assertEqual((shrunk.width, shrunk.height), (MAX_SIDE, 1200))
        with Image.open(io.BytesIO(shrunk.jpeg)) as image:
            self.assertEqual((image.format, image.size), ("JPEG", (MAX_SIDE, 1200)))
        with Image.open(io.BytesIO(shrunk.thumbnail)) as image:
            self.assertEqual(max(image.size), THUMB_SIDE)

    def test_small_photo_keeps_its_size(self):
        shrunk = shrink(io.BytesIO(image_bytes(40, 30)))
        self.assertEqual((shrunk.width, shrunk.height), (40, 30))

    def test_exif_is_removed_after_turning_the_photo(self):
        exif = Image.Exif()
        exif[0x0112] = 6  # Orientation: turned 90° clockwise
        exif[0x010F] = "PhoneMaker"
        shrunk = shrink(io.BytesIO(image_bytes(60, 20, exif=exif)))
        # Turned upright: portrait now.
        self.assertEqual((shrunk.width, shrunk.height), (20, 60))
        with Image.open(io.BytesIO(shrunk.jpeg)) as image:
            self.assertEqual(dict(image.getexif()), {})

    def test_transparent_png_becomes_a_jpeg(self):
        shrunk = shrink(io.BytesIO(image_bytes(10, 10, fmt="PNG", mode="RGBA", color=(0, 0, 0, 0))))
        with Image.open(io.BytesIO(shrunk.jpeg)) as image:
            self.assertEqual(image.format, "JPEG")
            self.assertEqual(image.getpixel((5, 5)), (255, 255, 255))

    def test_what_is_not_an_image_is_refused(self):
        with self.assertRaises(NotAPhoto):
            shrink(io.BytesIO(b"<script>alert(1)</script>"))
        with self.assertRaises(NotAPhoto):
            # A JPEG cut off halfway.
            shrink(io.BytesIO(image_bytes(400, 300)[:200]))

    def test_huge_images_are_refused(self):
        with mock.patch("uploads.images.MAX_PIXELS", 100), self.assertRaisesMessage(NotAPhoto, "too large"):
            shrink(io.BytesIO(image_bytes(20, 20)))

    def test_upload_must_be_there_and_not_too_large(self):
        with self.assertRaises(NotAPhoto):
            shrink_upload(None)
        big = SimpleUploadedFile("big.jpg", b"0" * 10, content_type="image/jpeg")
        big.size = 16 * 1024 * 1024
        with self.assertRaisesMessage(NotAPhoto, "larger than 15 MB"):
            shrink_upload(big)
        self.assertEqual(shrink_upload(uploaded_photo()).width, 40)


class PhotoTests(MediaFolderMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.map = Map.objects.create(name="Map")
        self.game = Game.objects.create(name="Game", description="", map=self.map, **open_now())
        self.red = Team.objects.create(game=self.game, color="#f00", name="Red")
        self.blue = Team.objects.create(game=self.game, color="#00f", name="Blue")
        self.alice = User.objects.create_user("alice")
        self.bob = User.objects.create_user("bob")
        self.desk = User.objects.create_user("desk")
        self.red.users.add(self.alice)
        self.blue.users.add(self.bob)
        self.game.helpdesk.add(self.desk)
        self.photo = Photo.store(self.game, shrink_upload(uploaded_photo()), user=self.alice,
                                 visible_to_team=self.red)

    def get(self, user, thumbnail=False):
        self.client.force_login(user)
        return self.client.get(game_url(self, "uploads.thumbnail" if thumbnail else "uploads.photo", self.photo.id))

    def test_files_are_stored_with_random_names(self):
        self.assertRegex(self.photo.file, rf"^photos/{self.game.id}/[0-9a-f]{{32}}\.jpg$")
        self.assertTrue(os.path.exists(os.path.join(self.media_root, self.photo.file)))
        self.assertTrue(os.path.exists(os.path.join(self.media_root, self.photo.thumbnail)))

    def test_the_team_and_the_helpdesk_see_it(self):
        for user in (self.alice, self.desk):
            response = self.get(user)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response["Content-Type"], "image/jpeg")
            self.assertEqual(response["Cache-Control"], "private, max-age=86400")
            self.assertEqual(b"".join(response.streaming_content)[:2], b"\xff\xd8")
        self.assertEqual(self.get(self.alice, thumbnail=True).status_code, 200)

    def test_other_teams_do_not(self):
        self.assertEqual(self.get(self.bob).status_code, 404)
        self.assertEqual(self.get(self.bob, thumbnail=True).status_code, 404)

    def test_a_photo_for_everyone(self):
        self.photo.visible_to_team = None
        self.photo.save()
        self.assertEqual(self.get(self.bob).status_code, 200)

    def test_not_from_another_game(self):
        other = Game.objects.create(name="Other", description="", map=self.map, **open_now())
        other.helpdesk.add(self.desk)
        self.client.force_login(self.desk)
        response = self.client.get(game_url(self, "uploads.photo", self.photo.id, game=other))
        self.assertEqual(response.status_code, 404)

    def test_logged_out(self):
        response = self.client.get(game_url(self, "uploads.photo", self.photo.id, role="helpdesk"))
        self.assertEqual(response.status_code, 302)

    @override_settings(MEDIA_SENDFILE=True)
    def test_behind_caddy_only_names_the_file(self):
        response = self.get(self.alice)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["X-Accel-Redirect"], "/" + self.photo.file)
        self.assertEqual(response.content, b"")
        self.assertEqual(self.get(self.bob).has_header("X-Accel-Redirect"), False)

    def test_deleting_the_photo_deletes_its_files(self):
        path = os.path.join(self.media_root, self.photo.file)
        with self.captureOnCommitCallbacks(execute=True):
            self.photo.delete()
        self.assertFalse(os.path.exists(path))

    def test_deleting_the_game_deletes_its_photos(self):
        path = os.path.join(self.media_root, self.photo.thumbnail)
        with self.captureOnCommitCallbacks(execute=True):
            self.game.delete()
        self.assertFalse(os.path.exists(path))


class ResetTests(MediaFolderMixin, TestCase):
    def test_a_reset_deletes_every_photo_of_the_game(self):
        from game.resetting import reset_game

        game_map = Map.objects.create(name="Map")
        game = Game.objects.create(name="Sim", description="", map=game_map, simulated=True)
        other = Game.objects.create(name="Other", description="", map=game_map, simulated=True)
        # A photo no feature points at, as a future feature might store one.
        photo = Photo.store(game, shrink_upload(uploaded_photo()))
        kept = Photo.store(other, shrink_upload(uploaded_photo()))
        path = os.path.join(self.media_root, photo.file)
        with self.captureOnCommitCallbacks(execute=True):
            reset_game(game)
        self.assertFalse(Photo.objects.filter(game=game).exists())
        self.assertFalse(os.path.exists(path))
        self.assertTrue(os.path.exists(os.path.join(self.media_root, kept.file)))
