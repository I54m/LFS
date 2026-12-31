import os
from django.test import TestCase, override_settings
from django.conf import settings

from filehost.models import UploadedFile


# Isolated test media root so that prod data is not altered
TEST_MEDIA_ROOT = os.path.join(settings.BASE_DIR, 'test_media/')

UPLOAD_TYPES = UploadedFile.UploadType.TYPES


######################################################################################################################
# ------------------------------------------------------------------------------------------------------------------ #
#                                       Views and File fetching Tests                                                #
# ------------------------------------------------------------------------------------------------------------------ #
######################################################################################################################

@override_settings(MEDIA_ROOT=os.path.join(TEST_MEDIA_ROOT, "ViewsTests"))
class ViewsTests(TestCase):
    pass
