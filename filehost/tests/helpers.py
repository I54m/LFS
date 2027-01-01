import os
import shutil
import tempfile
from unittest import mock, skipUnless

from django.conf import settings
from django.core.files import File
from django.test import override_settings

from filehost import tasks
from filehost.models import UploadedFile, post_save_hook
from i54m_apiuser.models import ApiUser

### Skip guard for tests requiring txt or zip previews ###

HAS_MIMETYPE_TOOL = shutil.which("mimetype") is not None
HAS_LIBREOFFICE = shutil.which("libreoffice") is not None

needs_preview_tools = skipUnless(
    HAS_MIMETYPE_TOOL and HAS_LIBREOFFICE,
    "zip and text previews need the `mimetype` command and LibreOffice",
)

### Test Data Files for upload ###

TEST_FILE = "filehost/test_file_uploads/test.54m"
TEST_FONT = "filehost/test_file_uploads/test.otf"
TEST_MODEL = "filehost/test_file_uploads/test.obj"
TEST_AUDIO = "filehost/test_file_uploads/test.mp3"
TEST_VIDEO = "filehost/test_file_uploads/test.mp4"
TEST_IMAGE = "filehost/test_file_uploads/test.png"
TEST_ZIP = "filehost/test_file_uploads/test.zip"
TEST_TEXT = "filehost/test_file_uploads/test.txt"
TEST_APPLICATION = "filehost/test_file_uploads/test.exe"

TEST_FILE_PATHS = (
    (TEST_FILE, "file"),
    (TEST_FONT, "font"),
    (TEST_MODEL, "model"),
    (TEST_AUDIO, "audio"),
    (TEST_VIDEO, "video"),
    (TEST_IMAGE, "image"),
    (TEST_ZIP, "zip"), 
    (TEST_TEXT, "text"),
    (TEST_APPLICATION, "application")
    )

# Isolated test media root so that prod data is not altered
TEST_MEDIA_ROOT = os.path.join(settings.BASE_DIR, 'test_media/')

UPLOAD_TYPES = UploadedFile.UploadType.TYPES


def create_test_apiusers(cls):
    cls.admin_user = ApiUser.objects.create_superuser(username="test_admin", password="password")
    cls.staff_user = ApiUser.objects.create(username="test_staff", password="password")
    cls.staff_user.is_staff = True
    cls.staff_user.save()
    cls.staff_user.refresh_from_db()
    cls.other_user = ApiUser.objects.create(username="test_user", password="password")
    cls.uploader_user = ApiUser.objects.create(username="test_uploader", password="password")


def create_test_uploaded_files(cls):
    create_test_apiusers(cls)
    for file_path in TEST_FILE_PATHS:
        for type in UPLOAD_TYPES:
            uf = UploadedFile(file=File(open(file_path[0], "rb")), upload_type=type, uploader=cls.uploader_user)
            uf.set_expiration()
            uf.save()
            # force run post_save_hook synchronically and refresh from db so that post save functions work correctly and are reflected in tests
            post_save_hook(instance=uf, created=True)
            uf.refresh_from_db()
            cls.uploaded_files[f"{type.lower()}-{file_path[1]}"] = uf
            

def delete_test_uploaded_files(cls):
    for key in cls.uploaded_files.keys():
        uploaded_file = cls.uploaded_files[key]
        uploaded_file.refresh_from_db()
        if uploaded_file.file and os.path.isfile(uploaded_file.file.path):
            os.remove(uploaded_file.file.path)
        if uploaded_file.thumbnail and os.path.isfile(uploaded_file.thumbnail.path):
            os.remove(uploaded_file.thumbnail.path)
        try:
            os.remove(uploaded_file.thumbnail_path)
            os.remove(uploaded_file.file_path)
        except:
            pass
        uploaded_file.delete()
    try:
        for root, dirs, files in os.walk(TEST_MEDIA_ROOT, topdown=False):
            for name in dirs:
                os.rmdir(os.path.join(root, name))
        os.rmdir(TEST_MEDIA_ROOT)
    except Exception as e:
        print(f"Failed to clean up all directories: {e}")
    else:
        print("All cleaned up!")

class TempMediaMixin:
    """Gives every test its own MEDIA_ROOT and stops thumbnails being generated"""

    def setUp(self):
        super().setUp()
        self.media_root = tempfile.mkdtemp(prefix="lfs_tests_")
        media_override = override_settings(MEDIA_ROOT=self.media_root)
        media_override.enable()
        self.addCleanup(media_override.disable)
        self.addCleanup(shutil.rmtree, self.media_root, ignore_errors=True)
        self.create_thumbnail = self._patch(mock.patch.object(tasks, "create_thumbnail"))

    def _patch(self, patcher):
        mocked = patcher.start()
        self.addCleanup(patcher.stop)
        return mocked

class TempPreviewCacheMixin:
    """Keeps thumbnail generation during tests away from the real preview cache"""

    @classmethod
    def setUpClass(cls):
        cache_dir = tempfile.mkdtemp(prefix="lfs_preview_")
        cls.addClassCleanup(shutil.rmtree, cache_dir, ignore_errors=True)
        # manager is reset so that a new one gets created using the temp cache
        for patcher in (mock.patch.object(tasks, "cache_dir", cache_dir),
                        mock.patch.object(tasks, "manager", None)):
            patcher.start()
            cls.addClassCleanup(patcher.stop)
        # Must come last: this runs setUpTestData, which already generates thumbnails
        super().setUpClass()