from celery import shared_task
import os, shutil, logging, posixpath, time, environ
from filehost.models import UploadedFile
from filehost.orphans import find_orphans, refusal_reason
from filehost.nas import nas_connection, NAS_PATH
from django.utils import timezone
from django.conf import settings
from stat import S_ISREG
from LFS.settings import env_file as ENV_FILE
from LFS.settings import DJANGO_ENV
from PIL import Image
from pathlib import Path

logger = logging.getLogger(__name__)

# Global Preview Manager Variable
manager = None
cache_dir = Path(settings.BASE_DIR) / "cache" / "preview"

# Initialize environment variables
env = environ.Env(DEBUG=(bool, False))

# Load environment variables
environ.Env.read_env(ENV_FILE)

# Local files newer than this are never treated as orphans
ORPHAN_MIN_AGE_SECONDS = 6 * 60 * 60
# Orphan cleanup only logs what it would delete unless this is explicitly set to False
ORPHAN_CLEANUP_DRY_RUN = env.bool('ORPHAN_CLEANUP_DRY_RUN', default=True)

@shared_task
def expire_files():
    """
    Task to periodically expire files and move them to the NAS archive if they have reached their expiration_date
    """    
    if (DJANGO_ENV == "local"):
        logger.info("Skipping Expiring files in dev environment!")
        return True

    try:
        # exception counter for for loop so that an exception does not stop all files from being processed, but only stops that current file
        exception_counter = 0

        # Fetch list of expired files that are not persistent
        expired_files = UploadedFile.objects.filter(persistent=False).filter(expiration_date__lte=timezone.now())
        
        with nas_connection() as sftp:
            for uploaded_file in expired_files:
                match uploaded_file.state:

                    # file is stored locally and has expired and will now be archived
                    case UploadedFile.State.LOCAL:
                        try:
                            uploaded_file.set_moving()
                            nas_file_path = posixpath.join(NAS_PATH, uploaded_file.file_path)

                            # Check that the file exists/is a file if not raise FileNotFoundError
                            if posixpath.isfile(uploaded_file.file.path):
                                # Move the file to the nas and mark as archived
                                sftp.put(uploaded_file.file.path, nas_file_path)
                                uploaded_file.set_archived(years=2)
                                uploaded_file.file.delete()

                                logger.info("Archived file: %s", uploaded_file.slug)
                            else:
                                raise FileNotFoundError(f"Could not verify the file with path: {uploaded_file.file.path} exists or is a file!")
                        except Exception:
                            exception_counter+=1
                            logger.exception("Failed to archive local expired file: %s with local path: %s.", uploaded_file.slug, uploaded_file.file.path)
                            continue

                    # file is stored on the nas archive and has expired, delete the file then delete the model
                    case UploadedFile.State.ARCHIVED:
                        try:
                            # Get the file on the nas archive and delete both the file and the model
                            nas_file_path = posixpath.join(NAS_PATH, uploaded_file.file_path)

                            try:
                                sftp.stat(nas_file_path)
                                sftp.remove(nas_file_path)
                            except FileNotFoundError:
                                logger.warning("NAS file missing for %s. Removing database record anyway.", uploaded_file.slug)

                            if uploaded_file.thumbnail and posixpath.isfile(uploaded_file.thumbnail.path):
                                uploaded_file.thumbnail.delete()
                            uploaded_file.delete()

                            logger.info("Deleted file: %s", uploaded_file.slug)
                        except Exception:
                            exception_counter+=1
                            logger.exception("Failed to delete archived expired file: %s with remote path: %s.", uploaded_file.slug, nas_file_path)
                            continue

        if exception_counter >= 1:
            raise Exception(f"Multiple exceptions ({exception_counter}) were encountered while archiving/deleting expired files, Please review logs for more info")

        return True
    except Exception:
        logger.exception("Expiring files has failed!")
        return False
    
@shared_task
def archive_files(slugs):
    """
    Task to forcefully archive files and move them to the NAS archive
    """
    try:
        # exception counter for for loop so that an exception does not stop all files from being processed, but only stops that current file
        exception_counter = 0
        
        with nas_connection() as sftp:
            for slug in slugs:
                uploaded_file = UploadedFile.objects.get(slug=slug)

                if uploaded_file.state == UploadedFile.State.LOCAL:
                        try:
                            uploaded_file.set_moving()
                            nas_file_path = posixpath.join(NAS_PATH, uploaded_file.file_path)

                            # Check that the file exists/is a file if not raise FileNotFoundError
                            if posixpath.isfile(uploaded_file.file.path):
                                # Move the file to the nas and mark as acrhived
                                sftp.put(uploaded_file.file.path, nas_file_path)
                                uploaded_file.set_archived(years=1)
                                uploaded_file.file.delete()

                                logger.info("Archived file: %s", slug)
                            else:
                                raise FileNotFoundError(f"Could not verify the file with path: {uploaded_file.file.path} exists or is a file!")
                        except Exception:
                            exception_counter+=1
                            logger.exception("Failed to archive local file: %s with local path: %s.", slug, uploaded_file.file.path)
                            continue

        if exception_counter >= 1:
            raise Exception(f"Multiple exceptions ({exception_counter}) were encountered while archiving files, Please review logs for more info")

        return True
    except Exception:
        logger.exception("Forcefully Archiving files has failed!")
        return False

@shared_task
def localise_files(slugs):
    """
    Task to forcfully dearchive files and move them to local storage
    """
    try:
        # exception counter for for loop so that an exception does not stop all files from being processed, but only stops that current file
        exception_counter = 0

        with nas_connection() as sftp:
            for slug in slugs:
                uploaded_file = UploadedFile.objects.get(slug=slug)

                if uploaded_file.state == UploadedFile.State.ARCHIVED:
                    try:
                        uploaded_file.set_moving()
                        # Establish file paths
                        archive_path = posixpath.join(NAS_PATH, uploaded_file.file_path)
                        local_path = posixpath.join(settings.MEDIA_ROOT, uploaded_file.file_path)
                        
                        # Retrive the file from the nas and move to local system while ensuring required variables are set to expected values
                        sftp.get(archive_path, local_path)
                        uploaded_file.file.name = uploaded_file.file_path
                        uploaded_file.state = UploadedFile.State.LOCAL
                        uploaded_file.set_expiration(months=6)
                        uploaded_file.save()

                        # Remove the file from the nas once we have got it on the local system and set all the required variables
                        sftp.remove(archive_path)

                        
                        logger.info("Localised file: %s", slug)
                    except Exception:
                        exception_counter+=1
                        logger.exception("Failed to localise archived file: %s", slug)
                        continue


        if exception_counter >= 1:
            raise Exception(f"Multiple exceptions ({exception_counter}) were encountered while archiving/deleting expired files, Please review logs for more info")

        return True
    except Exception:
        logger.exception("Forcefully Localising files has failed!")
        return False

@shared_task
def localise_file(slug: str): 
    """
    Task to dearchive a file and move it from the NAS Archive to local storage
    """
    try:
        with nas_connection() as sftp:
            #UploadedFile to retrive from the nas archive
            uploaded_file = UploadedFile.objects.get(slug=slug)

            # Check the file is actually Archived and not already being moved
            if uploaded_file.state == UploadedFile.State.ARCHIVED:
                uploaded_file.set_moving()
                
                # Establish file paths
                archive_path = posixpath.join(NAS_PATH, uploaded_file.file_path)
                local_path = posixpath.join(settings.MEDIA_ROOT, uploaded_file.file_path)
                
                # Retrive the file from the nas and move to local system while ensuring required variables are set to expected values
                sftp.get(archive_path, local_path)
                uploaded_file.file.name = uploaded_file.file_path
                uploaded_file.state = UploadedFile.State.LOCAL
                uploaded_file.set_expiration(months=6)
                uploaded_file.save()

                # Remove the file from the nas once we have got it on the local system and set all the required variables
                sftp.remove(archive_path)

                logger.info("Localised file: %s", slug)

                return True

            elif uploaded_file.state == UploadedFile.State.LOCAL:
                logger.warning("Could not de-archive file: %s, as it is already set to local and is not archived!", slug)
                return False
        
    except Exception:
        logger.exception("Dearchiving file: %s has failed!", slug)
        return False

@shared_task
def delete_archived_file(slug: str):
    """
    Task to delete an archived file
    """
    try:
        #UploadedFile to retrive from the nas archive
        uploaded_file = UploadedFile.objects.get(slug=slug)

        # Check the file is actually Archived
        if uploaded_file.state == UploadedFile.State.ARCHIVED:
            uploaded_file.set_moving()
            
            # Establish file paths
            archive_path = posixpath.join(NAS_PATH, uploaded_file.file_path)

            # Get the file on the nas archive and delete the file
            with nas_connection() as sftp:
                sftp.remove(archive_path)

            # Make sure that the instance itself has actually been deleted
            if UploadedFile.objects.filter(slug=uploaded_file.slug).count() > 0:
                uploaded_file.delete()

            logger.info("Deleted archived file: %s", slug)

            return True

        elif uploaded_file.state == UploadedFile.State.LOCAL:
            raise TypeError(f"Could not delete local file: {uploaded_file}, as it is not archived!")
        
    except Exception:
        logger.exception("Deleting archived file: %s has failed!", slug)
        return False
    
    
def _delete_orphans(label: str, candidates: list, remove) -> bool:
    """
    Works out which candidates are orphaned and removes them, unless the guard or dry-run mode says not to
    """
    # Load the slugs AFTER the files were listed, so that a file uploaded in between is still recognised
    known_slugs = set(UploadedFile.objects.values_list('slug', flat=True))
    orphans = find_orphans(candidates, known_slugs)

    # In dry-run mode every orphan is logged, so the list can be reviewed even if the guard would refuse
    if ORPHAN_CLEANUP_DRY_RUN:
        for path in orphans:
            logger.warning("Dry run, would delete orphaned %s file: %s", label, path)

    reason = refusal_reason(len(orphans), len(candidates), len(known_slugs))
    if reason is not None:
        logger.error("Refusing to clean up orphaned %s files: %s", label, reason)
        return False

    if not ORPHAN_CLEANUP_DRY_RUN:
        for path in orphans:
            logger.warning("Deleting orphaned %s file: %s", label, path)
            remove(path)
    return True

def _list_local_files() -> list:
    """
    Files under the upload_type directories that are old enough to be considered for cleanup
    """
    newest_allowed = time.time() - ORPHAN_MIN_AGE_SECONDS
    candidates = []
    for upload_type in UploadedFile.UploadType.TYPES:
        for dirpath, dirs, files in os.walk(os.path.join(settings.MEDIA_ROOT, upload_type)):
            for name in files:
                full_path = os.path.join(dirpath, name)
                # A new file can be on disk before its database row is committed
                if os.path.getmtime(full_path) <= newest_allowed:
                    candidates.append(full_path)
    return candidates

def _list_archived_files(sftp) -> list:
    candidates = []
    for upload_type in UploadedFile.UploadType.TYPES:
        for file_type in UploadedFile.FileType.TYPES:
            directory = posixpath.join(NAS_PATH, upload_type, file_type)
            try:
                entries = sftp.listdir_attr(directory)
            except FileNotFoundError:
                logger.info("Skipping missing NAS directory: %s", directory)
                continue
            candidates.extend(posixpath.join(directory, entry.filename) for entry in entries if S_ISREG(entry.st_mode))
    return candidates

@shared_task
def cleanup_orphaned_files_local():
    """
    Task to make sure that we remove files from local storage that no longer have an UploadedFile instance related to them for various reasons
    """
    return _delete_orphans("local", _list_local_files(), os.remove)

@shared_task
def cleanup_orphaned_files_archived():
    """
    Task to make sure that we remove files from the NAS archive that no longer have an UploadedFile instance related to them for various reasons
    """
    try:
        with nas_connection() as sftp:
            result = _delete_orphans("archived", _list_archived_files(sftp), sftp.remove)

        return result

    except Exception:
        logger.exception("Cleaning up orphaned archived files has failed!")
        return False

@shared_task
def cleanup_orphaned_files_async():
    """
    Orphan cleanup tasks combined into one method call
    """
    cleanup_orphaned_files_local.delay()
    cleanup_orphaned_files_archived.delay()
    
def test_sftp():
    try:
        logger.debug("Attempting sftp connection to NAS...")

        logger.debug("Connected, listing directories...")
        with nas_connection() as sftp:            
            sftp.listdir()
        
        logger.debug("Connection closed, everything seems to work!")

        return True
                
    except Exception:
        logger.exception("Testing sftp connection has failed!")
        return False


@shared_task
def create_thumbnail(slug: str):

    global manager

    if manager is None:
        from preview_generator.manager import PreviewManager
        manager = PreviewManager(str(cache_dir), create_folder=True)

    try:
        uploaded_file = UploadedFile.objects.get(slug=slug)
        # Setup Thumbnail paths and get filename
        filename = os.path.basename(uploaded_file.file_path)
        uploaded_file.thumbnail_path = posixpath.join(uploaded_file.upload_type, uploaded_file.file_type, "THUMBNAIL", filename)
        absolute_thumb_path = posixpath.join(settings.MEDIA_ROOT, uploaded_file.thumbnail_path)
        absolute_file_path = posixpath.join(settings.MEDIA_ROOT, uploaded_file.file_path)

        # Check that the thumbnail path exists if not create it
        thumbnail_dir = posixpath.join(settings.MEDIA_ROOT, uploaded_file.upload_type, uploaded_file.file_type, "THUMBNAIL")
        if not posixpath.exists(thumbnail_dir):
            os.mkdir(thumbnail_dir)

        thumbnail_ext = ""

        # If mime type is supported by the preview builder then we build a thumbnail preview of the file
        if uploaded_file.mime_type in manager.get_supported_mimetypes():
            logger.debug("mimetype is supported by preview builder!")
            try:
                new_thumbnail_file_path = ""
                
                if uploaded_file.mime_type in UploadedFile.FileType.SUPPORTED_ARCHIVE_MIMETYPES:
                    logger.debug("creating zip file preview...")
                    # Create the archive text preview using preview generator
                    archive_text_preview = manager.get_text_preview(file_path=absolute_file_path)
                    logger.debug("created zip file text preview!")
                    # Create a Jpeg of the text preview of the file
                    new_thumbnail_file_path = manager.get_jpeg_preview(file_path=archive_text_preview, height=512, width=512)
                    logger.debug("created zip file JPEG preview!")
                else:
                    logger.debug("creating standard JPEG preview...")      
                    # Create the thumbnail using preview generator
                    new_thumbnail_file_path = manager.get_jpeg_preview(file_path=absolute_file_path, height=512, width=512)
                    logger.debug("created standard JPEG preview!")

                logger.debug("Copying preview to new location...")
                # Copy the new thumbnail to it's permanent location
                thumbnail_ext = "jpeg"
                shutil.copy2(new_thumbnail_file_path, f"{absolute_thumb_path}.jpeg")
                absolute_thumb_path = f"{absolute_thumb_path}.jpeg"
            except Exception:
                logger.warning("Creating thumbnail for: %s has failed! Creating basic svg thumbnail...", slug, exc_info=True)
                # An error occurred during preivew generation, we will generate a basic svg preview instead
                svg = uploaded_file.generate_basic_svg_preview(filename)
                # Write to an svg thumbnail file
                thumbnail_ext = "svg"
                with open(f"{absolute_thumb_path}.svg", 'w') as svg_file:
                    svg_file.write(svg)
                    svg_file.close()
                absolute_thumb_path = f"{absolute_thumb_path}.svg"

        # Mimetype is not supported by preview generator so we make a basic svg of the slug and mimetype
        else:
            logger.info("Mimetype: %s is not supported by preview generator, creating basic svg...", uploaded_file.mime_type)
            svg = uploaded_file.generate_basic_svg_preview(filename)
            # Write to an svg thumbnail file
            thumbnail_ext = "svg"
            with open(f"{absolute_thumb_path}.svg", 'w') as svg_file:
                svg_file.write(svg)
                svg_file.close()
            absolute_thumb_path = f"{absolute_thumb_path}.svg"

        if not (thumbnail_ext == 'svg'):
            logger.debug("thumbnail is not an svg, attempting to resize...")
            # Resize the image to make sure that it is going to be 512x512
            img = Image.open(absolute_thumb_path)
            if img.width > 512 or img.height > 512:
                img.thumbnail((512, 512))
            # Save and close the thumbnail image regardless of whether we resized it or not as we still opened the image file
            img.save(absolute_thumb_path)
            # Capture thumbnail width and height while open
            uploaded_file.thumbnail_width = img.width
            uploaded_file.thumbnail_height = img.height

            img.close()

            logger.debug("thumbnail resized!")

        if (uploaded_file.file_type == UploadedFile.FileType.IMAGE):
            logger.debug("Uploaded file is an image, capturing width and height properties...")
            img = Image.open(absolute_file_path)
            uploaded_file.image_width = img.width
            uploaded_file.image_height = img.height
            img.close()
            logger.debug("Captured width and height properties!")

        logger.debug("Adjusting uploaded file thumbnail properties...")
        # Force point the thumbnail property to the new file and save
        uploaded_file.thumbnail_path = f"{uploaded_file.thumbnail_path}.{thumbnail_ext}"
        uploaded_file.thumbnail.name = uploaded_file.thumbnail_path
        uploaded_file.save()
        logger.debug("uploaded file properties adjusted! Thumbnail saved!")
    except Exception:
        logger.exception("Creating thumbnail for: %s has failed!", slug)