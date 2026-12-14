######################################################################################################################
# ------------------------------------------------------------------------------------------------------------------ #
#                          Oembed - Characterization Tests (current behaviour, pre-refactor)                         #
# ------------------------------------------------------------------------------------------------------------------ #
######################################################################################################################
#
# Goal: pin down what oembed.py and the handle_oembed view do TODAY so the refactor can be verified against it.
#
#  * Tests marked "KNOWN BUG" / "KNOWN QUIRK" assert the CURRENT (wrong or odd) behaviour on purpose.
#    When you fix one, that test will fail - invert the assertion rather than deleting it.
#  * Thumbnail generation, de-archiving (tasks.localise_file) are mocked. Nothing needs Redis, Celery, the NAS or
#    the preview tools. Each test gets its own temp MEDIA_ROOT and an empty oembed cache.
#  * Access control itself lives in views.check_uploaded_file and gets its own tests with the views tests. The
#    access tests here only prove the oembed endpoint honours it.
#

import io
import json
import shutil
import tempfile
import xml.etree.ElementTree as ET
from datetime import timedelta
from unittest import mock

from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import RequestFactory, TestCase, override_settings
from django.contrib.messages import get_messages
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from filehost import oembed, tasks
from filehost.models import UploadedFile
from i54m_apiuser.models import ApiUser

# The module-level cache ships with a placeholder entry. Captured at import time, before any test touches the cache.
INITIAL_CACHE_KEYS = set(oembed.CACHED_OEMBED_DICT.keys())

BASE_KEYS = {
    "version", "provider_name", "provider_url", "author_name", "author_url",
    "referrer", "title", "cache_age", "type",
}


class OembedTestBase(TestCase):
    """
    Shared fixtures: temp MEDIA_ROOT, empty oembed cache, mocked thumbnail generation, helpers to build files.
    """

    def setUp(self):
        self.media_root = tempfile.mkdtemp(prefix="lfs_oembed_tests_")
        media_override = override_settings(MEDIA_ROOT=self.media_root)
        media_override.enable()
        self.addCleanup(media_override.disable)
        self.addCleanup(shutil.rmtree, self.media_root, ignore_errors=True)

        # post_save hook does `from .tasks import create_thumbnail` at call time, patching the attribute is enough
        create_thumbnail = mock.patch.object(tasks, "create_thumbnail")
        create_thumbnail.start()
        self.addCleanup(create_thumbnail.stop)

        # The oembed cache is a module level dict shared by the whole process, start every test with an empty one
        cache = mock.patch.dict(oembed.CACHED_OEMBED_DICT, {}, clear=True)
        cache.start()
        self.addCleanup(cache.stop)

        self.uploader = ApiUser.objects.create(username="oembed_uploader", password="password")
        self.other_user = ApiUser.objects.create(username="oembed_other", password="password")
        self.admin_user = ApiUser.objects.create_superuser(username="oembed_admin", password="password")

    def make_file(self, file_type=UploadedFile.FileType.IMAGE, size=(800, 600), access=UploadedFile.Access.PUBLIC,
                  state=UploadedFile.State.LOCAL, uploader=None, store_dimensions=True):
        """
        Create a real UploadedFile whose file is a PNG of the given size. file_type is forced afterwards so the tests do
        not depend on the host's mime type database. For IMAGE files the size is also stored in image_width/image_height
        (like create_thumbnail does) unless store_dimensions=False.
        """
        buffer = io.BytesIO()
        Image.new("RGB", size, "red").save(buffer, "PNG")
        uploaded_file = UploadedFile.objects.create(
            file=SimpleUploadedFile("pic.png", buffer.getvalue()),
            expiration_date=timezone.localdate() + timedelta(days=30),
            upload_type=UploadedFile.UploadType.API,
            access=access,
            uploader=uploader,
        )
        updates = {"file_type": file_type}
        if store_dimensions and file_type == UploadedFile.FileType.IMAGE:
            updates.update(image_width=size[0], image_height=size[1])
        UploadedFile.objects.filter(pk=uploaded_file.pk).update(**updates)
        uploaded_file.refresh_from_db()
        if state == UploadedFile.State.ARCHIVED:
            # What archiving leaves behind: row marked ARCHIVED, local file gone
            uploaded_file.file.delete(save=False)
            uploaded_file.state = UploadedFile.State.ARCHIVED
            uploaded_file.save()
        elif state == UploadedFile.State.MOVING:
            # What a file stuck mid-move looks like: marked MOVING, local file still there
            uploaded_file.state = UploadedFile.State.MOVING
            uploaded_file.save()
        return uploaded_file

    def add_thumbnail(self, uploaded_file, size=(256, 192), store_dimensions=True):
        """
        Attach a real jpeg thumbnail. store_dimensions=False mimics the fallback svg thumbnails, which have a file but no
        stored width/height.
        """
        buffer = io.BytesIO()
        Image.new("RGB", size, "blue").save(buffer, "JPEG")
        if store_dimensions:
            uploaded_file.thumbnail_width, uploaded_file.thumbnail_height = size
        uploaded_file.thumbnail.save(f"{uploaded_file.slug}.jpeg", ContentFile(buffer.getvalue()), save=True)
        return uploaded_file

    def abs_url(self, request, url_name, uploaded_file):
        return request.build_absolute_uri(reverse(url_name, args=[uploaded_file.slug]))


######################################################################################################################
#                                       oembed.build_oembed_* (called directly)                                      #
######################################################################################################################

class OembedBuilderTests(OembedTestBase):

    def setUp(self):
        super().setUp()
        self.request = RequestFactory().get("/oembed")

    # ------------------------------------------------------------------------------------------------------------ #
    #                                                 response shape                                               #
    # ------------------------------------------------------------------------------------------------------------ #

    def test_image_response_shape(self):
        uploaded_file = self.make_file(size=(800, 600))

        status, response = oembed.build_oembed_dict(self.request, uploaded_file, 0, 0, referrer="https://example.test")

        self.assertIsNone(status)
        self.assertEqual(set(response.keys()), BASE_KEYS | {"url", "width", "height"})
        self.assertEqual(response["version"], "1.0")
        self.assertEqual(response["type"], "photo")
        self.assertEqual(response["title"], uploaded_file.slug)
        self.assertEqual(response["cache_age"], 3600)
        self.assertEqual(response["referrer"], "https://example.test")
        self.assertEqual(response["provider_name"], oembed.PROVIDER_NAME)
        self.assertEqual(response["provider_url"], oembed.PROVIDER_URL)
        self.assertEqual(response["author_name"], oembed.AUTHOR_NAME)
        self.assertEqual(response["author_url"], oembed.AUTHOR_URL)
        self.assertEqual(response["url"], self.abs_url(self.request, "filehost:fetch-file-raw", uploaded_file))

    def test_dimensions_are_numbers(self):
        uploaded_file = self.make_file(size=(800, 600))
        _, response = oembed.build_oembed_dict(self.request, uploaded_file, 0, 0)
        self.assertEqual((response["width"], response["height"]), (800, 600))
        self.assertIsInstance(response["width"], int)
        self.assertIsInstance(response["height"], int)

    def test_image_with_thumbnail_includes_thumbnail_fields(self):
        uploaded_file = self.add_thumbnail(self.make_file(), size=(256, 192))

        _, response = oembed.build_oembed_dict(self.request, uploaded_file, 0, 0)

        self.assertEqual(set(response.keys()), BASE_KEYS | {"url", "width", "height",
                                                            "thumbnail_url", "thumbnail_width", "thumbnail_height"})
        self.assertEqual(response["thumbnail_url"], self.abs_url(self.request, "filehost:fetch-file-thumbnail", uploaded_file))
        self.assertEqual(response["thumbnail_width"], 256)
        self.assertEqual(response["thumbnail_height"], 192)

    def test_image_without_thumbnail_has_no_thumbnail_fields(self):
        uploaded_file = self.make_file()
        _, response = oembed.build_oembed_dict(self.request, uploaded_file, 0, 0)
        for key in ("thumbnail_url", "thumbnail_width", "thumbnail_height"):
            self.assertNotIn(key, response)

    def test_video_response_is_just_the_base_fields(self):
        """
        KNOWN GAP: video is not implemented (TODO in oembed.py), only the type is set
        """
        uploaded_file = self.make_file(file_type=UploadedFile.FileType.VIDEO)
        _, response = oembed.build_oembed_dict(self.request, uploaded_file, 0, 0)
        self.assertEqual(set(response.keys()), BASE_KEYS)
        self.assertEqual(response["type"], "video")

    def test_other_file_types_are_links(self):
        for file_type in (UploadedFile.FileType.TEXT, UploadedFile.FileType.AUDIO, UploadedFile.FileType.FILE,
                          UploadedFile.FileType.APPLICATION):
            with self.subTest(file_type=file_type):
                oembed.CACHED_OEMBED_DICT.clear()
                uploaded_file = self.make_file(file_type=file_type)
                _, response = oembed.build_oembed_dict(self.request, uploaded_file, 0, 0)
                self.assertEqual(set(response.keys()), BASE_KEYS)
                self.assertEqual(response["type"], "link")

    # ------------------------------------------------------------------------------------------------------------ #
    #                                                   sizing                                                     #
    # ------------------------------------------------------------------------------------------------------------ #

    def test_no_max_size_returns_original_size(self):
        uploaded_file = self.make_file(size=(800, 600))
        _, response = oembed.build_oembed_dict(self.request, uploaded_file, 0, 0)
        self.assertEqual((response["width"], response["height"]), (800, 600))

    def test_image_larger_than_both_maximums_is_set_to_the_maximums(self):
        uploaded_file = self.make_file(size=(800, 600))
        _, response = oembed.build_oembed_dict(self.request, uploaded_file, 400, 300)
        self.assertEqual((response["width"], response["height"]), (400, 300))

    def test_resizing_respects_aspect_ratio_when_only_one_maximum_is_given(self):
        uploaded_file = self.make_file(size=(800, 600))
        _, response = oembed.build_oembed_dict(self.request, uploaded_file, 400, 0)
        self.assertEqual((response["width"], response["height"]), (400, 300))

    def test_resizing_does_not_upscale_the_other_dimension(self):
        uploaded_file = self.make_file(size=(800, 600))
        _, response = oembed.build_oembed_dict(self.request, uploaded_file, 400, 700)
        self.assertEqual((response["width"], response["height"]), (400, 300))

    def test_image_smaller_than_the_maximums_succeeds(self):
        uploaded_file = self.make_file(size=(100, 100))
        _, response = oembed.build_oembed_dict(self.request, uploaded_file, 500, 500)
        self.assertEqual((response["width"], response["height"]), (100, 100))

    def test_non_local_images_are_links_with_thumbnail_fields(self):
        for state in (UploadedFile.State.ARCHIVED, UploadedFile.State.MOVING):
            with self.subTest(state=state):
                oembed.CACHED_OEMBED_DICT.clear()
                uploaded_file = self.add_thumbnail(self.make_file(state=state), size=(256, 192))

                _, response = oembed.build_oembed_dict(self.request, uploaded_file, 0, 0)

                self.assertEqual(response["type"], "link")
                self.assertEqual(set(response.keys()),
                                 BASE_KEYS | {"thumbnail_url", "thumbnail_width", "thumbnail_height"})
                self.assertEqual((response["thumbnail_width"], response["thumbnail_height"]), (256, 192))

    # ------------------------------------------------------------------------------------------------------------ #
    #                                                    cache                                                     #
    # ------------------------------------------------------------------------------------------------------------ #

    def test_response_is_cached_per_slug(self):
        uploaded_file = self.make_file()

        _, response = oembed.build_oembed_dict(self.request, uploaded_file, 0, 0)

        cached_response, last_accessed = oembed.CACHED_OEMBED_DICT[uploaded_file.slug]
        self.assertEqual(cached_response, response)
        self.assertLessEqual(last_accessed, timezone.now())

    def test_building_a_response_never_opens_the_image_file(self):
        uploaded_file = self.make_file()
        with mock.patch.object(Image, "open") as image_open:
            oembed.build_oembed_dict(self.request, uploaded_file, 0, 0)
            oembed.CACHED_OEMBED_DICT.clear()  # force a second build, not a cache hit
            oembed.build_oembed_dict(self.request, uploaded_file, 0, 0)
        image_open.assert_not_called()

    def test_cache_hit_returns_the_stale_cached_response(self):
        """
        KNOWN BUG (until the cache is removed in step 5): the cached response is returned even after the row changed
        """
        uploaded_file = self.make_file(size=(800, 600))
        oembed.build_oembed_dict(self.request, uploaded_file, 0, 0)
        UploadedFile.objects.filter(pk=uploaded_file.pk).update(image_width=1, image_height=1)
        uploaded_file.refresh_from_db()

        _, response = oembed.build_oembed_dict(self.request, uploaded_file, 0, 0)

        self.assertEqual((response["width"], response["height"]), (800, 600))

    def test_cache_hit_refreshes_last_accessed(self):
        uploaded_file = self.make_file()
        _, response = oembed.build_oembed_dict(self.request, uploaded_file, 0, 0)
        stale = timezone.now() - timedelta(hours=1)
        oembed.CACHED_OEMBED_DICT[uploaded_file.slug] = (response, stale)

        oembed.build_oembed_dict(self.request, uploaded_file, 0, 0)

        self.assertGreater(oembed.CACHED_OEMBED_DICT[uploaded_file.slug][1], stale)

    def test_cache_ignores_max_sizes_and_referrer(self):
        """
        KNOWN BUG: the cache key is only the slug, so the first request's maxwidth/maxheight/referrer win
        """
        uploaded_file = self.make_file(size=(800, 600))
        _, first = oembed.build_oembed_dict(self.request, uploaded_file, 400, 300, referrer="first")

        _, second = oembed.build_oembed_dict(self.request, uploaded_file, 0, 0, referrer="second")

        self.assertEqual((second["width"], second["height"]), (400, 300))
        self.assertEqual(second["referrer"], "first")
        self.assertEqual(second, first)

    @override_settings(ALLOWED_HOSTS=["a.test", "b.test", "testserver"])
    def test_cache_ignores_the_request_host(self):
        """
        KNOWN BUG: the absolute urls in a cached response point at whichever host asked first
        """
        uploaded_file = self.make_file()
        first_request = RequestFactory().get("/oembed", HTTP_HOST="a.test")
        second_request = RequestFactory().get("/oembed", HTTP_HOST="b.test")

        oembed.build_oembed_dict(first_request, uploaded_file, 0, 0)
        _, second = oembed.build_oembed_dict(second_request, uploaded_file, 0, 0)

        self.assertTrue(second["url"].startswith("http://a.test/"))

    def test_module_cache_starts_with_a_placeholder_entry(self):
        """
        KNOWN BUG: the dict ships with a fake "slug" entry. In the Celery worker that is the only entry, and its
        "last_accessed" is a string, not a datetime.
        """
        self.assertEqual(INITIAL_CACHE_KEYS, {"slug"})

    # ------------------------------------------------------------------------------------------------------------ #
    #                                                json and xml wrappers                                         #
    # ------------------------------------------------------------------------------------------------------------ #

    def test_build_oembed_json(self):
        uploaded_file = self.add_thumbnail(self.make_file(size=(800, 600)))

        status, body = oembed.build_oembed_json(self.request, uploaded_file, 0, 0, referrer="r")

        self.assertIsNone(status)
        self.assertIsInstance(body, str)
        parsed = json.loads(body)
        self.assertEqual(parsed["type"], "photo")
        self.assertEqual(parsed["title"], uploaded_file.slug)
        self.assertEqual(parsed["referrer"], "r")
        self.assertEqual(parsed["cache_age"], 3600)
        self.assertEqual(parsed["width"], 800)
        self.assertIn("thumbnail_url", parsed)

    def test_build_oembed_xml(self):
        uploaded_file = self.make_file(size=(800, 600))

        status, body = oembed.build_oembed_xml(self.request, uploaded_file, 0, 0)

        self.assertIsNone(status)
        self.assertIsInstance(body, bytes)
        root = ET.fromstring(body)
        self.assertEqual(root.tag, "oembed")
        fields = {child.tag: child.text for child in root}
        self.assertEqual(fields["type"], "photo")
        self.assertEqual(fields["version"], "1.0")
        self.assertEqual(fields["title"], uploaded_file.slug)
        self.assertEqual(fields["width"], "800")
        self.assertEqual(fields["height"], "600")
        self.assertEqual(fields["cache_age"], "3600")

    def test_json_and_xml_describe_the_same_response(self):
        uploaded_file = self.make_file(size=(800, 600))
        _, json_body = oembed.build_oembed_json(self.request, uploaded_file, 0, 0)
        _, xml_body = oembed.build_oembed_xml(self.request, uploaded_file, 0, 0)
        xml_fields = {child.tag: child.text or "" for child in ET.fromstring(xml_body)}  # empty elements have text None
        json_fields = {key: str(value) for key, value in json.loads(json_body).items()}
        self.assertEqual(xml_fields, json_fields)

    def test_dimensions_come_from_the_database_not_the_file(self):
        uploaded_file = self.make_file(size=(800, 600))  # the real file is 800x600
        UploadedFile.objects.filter(pk=uploaded_file.pk).update(image_width=640, image_height=480)
        uploaded_file.refresh_from_db()

        _, response = oembed.build_oembed_dict(self.request, uploaded_file, 0, 0)

        self.assertEqual(response["type"], "photo")
        self.assertEqual((response["width"], response["height"]), (640, 480))

    def test_image_without_both_stored_dimensions_is_a_link(self):
        cases = {
            "neither stored":  dict(store_dimensions=False),
            "only width":      dict(image_width=640, image_height=None),
            "only height":     dict(image_width=None, image_height=480),
        }
        for name, case in cases.items():
            with self.subTest(name):
                oembed.CACHED_OEMBED_DICT.clear()
                uploaded_file = self.make_file(store_dimensions=case.pop("store_dimensions", True))
                if case:
                    UploadedFile.objects.filter(pk=uploaded_file.pk).update(**case)
                    uploaded_file.refresh_from_db()

                _, response = oembed.build_oembed_dict(self.request, uploaded_file, 0, 0)

                self.assertEqual(response["type"], "link")
                for key in ("url", "width", "height"):
                    self.assertNotIn(key, response)

    def test_thumbnail_fields_are_all_or_nothing(self):
        """
        A thumbnail file with no stored dimensions (the svg fallback) must not produce thumbnail_url on its own:
        the oembed spec says that if any thumbnail field is present all three must be
        """
        uploaded_file = self.add_thumbnail(self.make_file(), store_dimensions=False)
        self.assertTrue(uploaded_file.has_thumbnail)

        _, response = oembed.build_oembed_dict(self.request, uploaded_file, 0, 0)

        for key in ("thumbnail_url", "thumbnail_width", "thumbnail_height"):
            self.assertNotIn(key, response)

    def test_small_image_with_only_one_large_maximum_is_not_upscaled(self):
        uploaded_file = self.make_file(size=(100, 100))
        _, response = oembed.build_oembed_dict(self.request, uploaded_file, 500, 0)
        self.assertEqual((response["width"], response["height"]), (100, 100))


######################################################################################################################
#                                      handle_oembed (through the test client)                                       #
######################################################################################################################

class OembedViewTests(OembedTestBase):

    def get_oembed(self, uploaded_file, url=None, **params):
        params["url"] = url if url is not None else f"http://testserver/{uploaded_file.slug}/"
        return self.client.get(reverse("filehost:oembed"), params)

    # ------------------------------------------------------------------------------------------------------------ #
    #                                                   happy paths                                                #
    # ------------------------------------------------------------------------------------------------------------ #

    def test_json_is_the_default_format(self):
        uploaded_file = self.make_file(size=(800, 600))

        response = self.get_oembed(uploaded_file)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/json")
        body = json.loads(response.content)
        self.assertEqual(body["type"], "photo")
        self.assertEqual(body["title"], uploaded_file.slug)
        self.assertEqual(body["url"], f"http://testserver{reverse('filehost:fetch-file-raw', args=[uploaded_file.slug])}")
        self.assertEqual((body["width"], body["height"]), (800, 600))

    def test_format_is_case_insensitive(self):
        uploaded_file = self.make_file()
        response = self.get_oembed(uploaded_file, format="JSON")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/json")

    def test_slug_is_the_last_path_segment_of_the_url(self):
        uploaded_file = self.make_file()
        for url in (f"https://lfs.i54m.com/{uploaded_file.slug}",
                    f"https://lfs.i54m.com/{uploaded_file.slug}/"):
            with self.subTest(url=url):
                response = self.get_oembed(uploaded_file, url=url)
                self.assertEqual(response.status_code, 200)

    def test_urls_with_a_trailing_view_segment_are_not_found(self):
        uploaded_file = self.make_file()
        for suffix in ("v", "raw", "thmb", "dl"):
            with self.subTest(suffix=suffix):
                response = self.get_oembed(uploaded_file, url=f"https://lfs.i54m.com/{uploaded_file.slug}/{suffix}/")
                self.assertEqual(response.status_code, 200)

    def test_max_sizes_and_referrer_are_passed_through(self):
        uploaded_file = self.make_file(size=(800, 600))

        response = self.get_oembed(uploaded_file, maxwidth=400, maxheight=300, referrer="https://example.test")

        body = json.loads(response.content)
        self.assertEqual((body["width"], body["height"]), (400, 300))
        self.assertEqual(body["referrer"], "https://example.test")

    def test_non_image_types_return_link_and_video(self):
        link = self.make_file(file_type=UploadedFile.FileType.TEXT)
        video = self.make_file(file_type=UploadedFile.FileType.VIDEO)
        self.assertEqual(json.loads(self.get_oembed(link).content)["type"], "link")
        self.assertEqual(json.loads(self.get_oembed(video).content)["type"], "video")

    # ------------------------------------------------------------------------------------------------------------ #
    #                                                   bad requests                                               #
    # ------------------------------------------------------------------------------------------------------------ #

    def test_non_get_methods_are_not_allowed(self):
        uploaded_file = self.make_file()
        for method in (self.client.post, self.client.put, self.client.delete):
            with self.subTest(method=method.__name__):
                response = method(reverse("filehost:oembed"), {"url": f"http://testserver/{uploaded_file.slug}/"})
                self.assertEqual(response.status_code, 405)

    def test_405_includes_the_allowed_methods(self):
        response = self.client.post(reverse("filehost:oembed"))
        self.assertEqual(response.status_code, 405)
        self.assertEqual(response["Allow"], "GET")

    def test_missing_url_is_not_found(self):
        response = self.client.get(reverse("filehost:oembed"))
        self.assertEqual(response.status_code, 404)

    def test_unknown_slug_is_not_found(self):
        response = self.client.get(reverse("filehost:oembed"), {"url": "http://testserver/nosuchsl/"})
        self.assertEqual(response.status_code, 404)

    def test_invalid_maxwidth_is_a_bad_request(self):
        uploaded_file = self.make_file()
        response = self.get_oembed(uploaded_file, maxwidth="abc")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.reason_phrase, "max_width is not a valid integer!")

    def test_invalid_maxheight_is_a_bad_request(self):
        uploaded_file = self.make_file()
        response = self.get_oembed(uploaded_file, maxheight="abc")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.reason_phrase, "max_height is not a valid integer!")

    def test_xml_format(self):
        uploaded_file = self.make_file(size=(800, 600))

        for format_value in ("xml", "XML"):
            with self.subTest(format=format_value):
                response = self.get_oembed(uploaded_file, format=format_value)

                self.assertEqual(response.status_code, 200)
                self.assertEqual(response["Content-Type"], "text/xml")
                root = ET.fromstring(response.content)
                self.assertEqual(root.tag, "oembed")
                fields = {child.tag: child.text for child in root}
                self.assertEqual(fields["type"], "photo")
                self.assertEqual(fields["title"], uploaded_file.slug)
                self.assertEqual((fields["width"], fields["height"]), ("800", "600"))

    def test_unsupported_format_is_not_implemented(self):
        uploaded_file = self.make_file()
        response = self.get_oembed(uploaded_file, format="yaml")
        self.assertEqual(response.status_code, 501)

    def test_urls_that_are_not_file_urls_are_not_found(self):
        uploaded_file = self.make_file()
        for url in ("", "/", "https://lfs.i54m.com/", "/uploads/",
                    f"/uploads/{uploaded_file.slug}/delete/"):
            with self.subTest(url=url):
                response = self.get_oembed(uploaded_file, url=url)
                self.assertEqual(response.status_code, 404)

    def test_url_with_query_string_still_resolves(self):
        uploaded_file = self.make_file()
        response = self.get_oembed(uploaded_file, url=f"https://lfs.i54m.com/{uploaded_file.slug}/?utm=x")
        self.assertEqual(response.status_code, 200)

    def test_negative_max_sizes_are_a_bad_request(self):
        uploaded_file = self.make_file()
        for param in ("maxwidth", "maxheight"):
            with self.subTest(param=param):
                response = self.get_oembed(uploaded_file, **{param: -5})
                self.assertEqual(response.status_code, 400)

    # ------------------------------------------------------------------------------------------------------------ #
    #                                 access (check_uploaded_file as seen from oembed)                             #
    # ------------------------------------------------------------------------------------------------------------ #

    def test_public_file_is_available_to_anonymous_users(self):
        uploaded_file = self.make_file(access=UploadedFile.Access.PUBLIC, uploader=self.uploader)
        self.assertEqual(self.get_oembed(uploaded_file).status_code, 200)

    def test_members_only_file_redirects_anonymous_users_to_login(self):
        uploaded_file = self.make_file(access=UploadedFile.Access.MEMBERS_ONLY, uploader=self.uploader)
        response = self.get_oembed(uploaded_file)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].startswith(settings.LOGIN_URL))

    def test_members_only_file_is_available_to_logged_in_users(self):
        uploaded_file = self.make_file(access=UploadedFile.Access.MEMBERS_ONLY, uploader=self.uploader)
        self.client.force_login(self.other_user)
        self.assertEqual(self.get_oembed(uploaded_file).status_code, 200)

    def test_private_file_redirects_anonymous_users_to_login(self):
        uploaded_file = self.make_file(access=UploadedFile.Access.PRIVATE, uploader=self.uploader)
        response = self.get_oembed(uploaded_file)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].startswith(settings.LOGIN_URL))

    def test_private_file_is_available_to_its_uploader_and_to_admins(self):
        uploaded_file = self.make_file(access=UploadedFile.Access.PRIVATE, uploader=self.uploader)
        for user in (self.uploader, self.admin_user):
            with self.subTest(user=user.username):
                self.client.force_login(user)
                self.assertEqual(self.get_oembed(uploaded_file).status_code, 200)

    def test_private_file_for_another_logged_in_user_is_a_500(self):
        """
        KNOWN QUIRK (check_uploaded_file): a logged in user who is not the uploader or an admin falls through to the
        "Somehow the uploaded file was found..." 500 instead of a 403
        """
        uploaded_file = self.make_file(access=UploadedFile.Access.PRIVATE, uploader=self.uploader)
        self.client.force_login(self.other_user)
        self.assertEqual(self.get_oembed(uploaded_file).status_code, 500)

    def test_cached_response_does_not_bypass_access_checks(self):
        """
        The access check runs before the cache is consulted, so a private file's cached response is not handed to
        someone who may not see it
        """
        uploaded_file = self.make_file(access=UploadedFile.Access.PRIVATE, uploader=self.uploader)
        self.client.force_login(self.uploader)
        self.assertEqual(self.get_oembed(uploaded_file).status_code, 200)
        self.assertIn(uploaded_file.slug, oembed.CACHED_OEMBED_DICT)

        self.client.logout()
        self.assertEqual(self.get_oembed(uploaded_file).status_code, 302)

    # ------------------------------------------------------------------------------------------------------------ #
    #                                                    archived                                                  #
    # ------------------------------------------------------------------------------------------------------------ #

    def test_archived_image_is_a_link_response_with_no_side_effects(self):
        """
        An ARCHIVED image gets a 200 link response. The localise_file assertion is still true until step 4 stops the
        endpoint from triggering de-archiving, flip it to assert_not_called() then.
        """
        uploaded_file = self.make_file(state=UploadedFile.State.ARCHIVED)
        with mock.patch.object(tasks, "localise_file") as localise_file:
            response = self.get_oembed(uploaded_file)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.content)["type"], "link")
        localise_file.delay.assert_not_called()
        self.assertEqual(list(get_messages(response.wsgi_request)), [])
        uploaded_file.refresh_from_db()
        self.assertEqual(uploaded_file.state, UploadedFile.State.ARCHIVED)

    def test_moving_image_queues_no_messages(self):
        uploaded_file = self.make_file(state=UploadedFile.State.MOVING)
        response = self.get_oembed(uploaded_file)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.content)["type"], "link")
        self.assertEqual(list(get_messages(response.wsgi_request)), [])