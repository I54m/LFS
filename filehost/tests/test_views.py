import os
from django.test import TestCase, override_settings

from filehost.models import UploadedFile

from filehost.tests.helpers import TEST_MEDIA_ROOT, UPLOAD_TYPES



######################################################################################################################
# ------------------------------------------------------------------------------------------------------------------ #
#                                       Views and File fetching Tests                                                #
# ------------------------------------------------------------------------------------------------------------------ #
######################################################################################################################

@override_settings(MEDIA_ROOT=os.path.join(TEST_MEDIA_ROOT, "ViewsTests"))
class ViewsTests(TestCase):
    pass
