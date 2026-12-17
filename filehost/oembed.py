from django.http import HttpRequest
from django.core.serializers.json import DjangoJSONEncoder
from django.urls import reverse
from .models import UploadedFile
from dicttoxml import dicttoxml
import json 

PROVIDER_NAME = "lfs.i54m.com"
PROVIDER_URL = "https://lfs.i54m.com"

AUTHOR_NAME = "I54m"
AUTHOR_URL = "https://i54m.com"

CACHE_AGE = 3600


def scaled_size(width: int, height: int, max_width: int, max_height: int):
    if width <= 0:
        raise ValueError("width must be a positive integer!")
    if height <= 0:
        raise ValueError("height must be a positive integer!")
    if max_width < 0:
        raise ValueError("max_width must not be a negative integer!")
    if max_height < 0:
        raise ValueError("max_height must not be a negative integer!")

    scale = 1.0

    if max_width:
        scale = min(scale, max_width / width)
    if max_height:
        scale = min(scale, max_height / height)

    if scale >= 1.0:
        return (width, height)

    new_width = max(1, round(width * scale))
    new_height = max(1, round(height * scale))

    return (new_width, new_height)

def _thumbnail_fields(request, uploaded_file):
    if (uploaded_file.has_thumbnail and uploaded_file.thumbnail_width is not None and uploaded_file.thumbnail_height is not None):
        return {
            "thumbnail_url": f"{request.build_absolute_uri(reverse("filehost:fetch-file-thumbnail", args=[uploaded_file.slug]))}",
            "thumbnail_width": uploaded_file.thumbnail_width,
            "thumbnail_height": uploaded_file.thumbnail_height
        }
    else:
        return {}

# TODO oembed more file types
def build_oembed_dict(request: HttpRequest, uploaded_file: UploadedFile, max_width, max_height, referrer=""):
    oembed_response = {
        "version": "1.0",
        "provider_name": f"{PROVIDER_NAME}",
        "provider_url": f"{PROVIDER_URL}",
        "author_name": f"{AUTHOR_NAME}",
        "author_url": f"{AUTHOR_URL}",
        "referrer": f"{referrer}",
        "title": f"{uploaded_file.slug}",
        "cache_age": CACHE_AGE,
    }
    
    match uploaded_file.file_type:

        case UploadedFile.FileType.IMAGE:

            has_dimensions = uploaded_file.image_width is not None and uploaded_file.image_height is not None

            if uploaded_file.state == UploadedFile.State.LOCAL and has_dimensions:
                oembed_response["type"] = "photo"

                oembed_response["width"], oembed_response["height"] = scaled_size(uploaded_file.image_width, uploaded_file.image_height, max_width, max_height)

                oembed_response["url"] = f"{request.build_absolute_uri(reverse("filehost:fetch-file-raw", args=[uploaded_file.slug]))}"

            else:
                oembed_response["type"] = "link"

        case UploadedFile.FileType.VIDEO:
            oembed_response["type"] = "video"
            # TODO oembed video

        case _:
            # Default type. If the uploaded_file is not an image or video we will just link to it
            oembed_response["type"] = "link"

    # Add thumbnail and dimensions to the reponse, if available
    oembed_response |= _thumbnail_fields(request, uploaded_file)

    return oembed_response




def build_oembed_json(request: HttpRequest, uploaded_file: UploadedFile, max_width, max_height, referrer=""):
    # Convert dict to JSON string then return
    return json.dumps(build_oembed_dict(request, uploaded_file, max_width, max_height, referrer), cls=DjangoJSONEncoder)
    

def build_oembed_xml(request: HttpRequest, uploaded_file: UploadedFile, max_width, max_height, referrer=""):
    # convert dictionary to XML String then return
    return dicttoxml(build_oembed_dict(request, uploaded_file, max_width, max_height, referrer), custom_root="oembed", attr_type=False)