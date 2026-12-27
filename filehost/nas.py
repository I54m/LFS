import logging, paramiko, environ
from contextlib import contextmanager
from LFS.settings import env_file as ENV_FILE

logger = logging.getLogger(__name__)

# Initialize environment variables
env = environ.Env(DEBUG=(bool, False))

# Load environment variables
environ.Env.read_env(ENV_FILE)

# NAS connection details
NAS_HOST = env('NAS_HOST')
NAS_SFTP_PORT = env.int('NAS_SFTP_PORT')
NAS_USERNAME = env('NAS_USERNAME')
NAS_PATH = env('NAS_PATH')
PRIVATE_KEY_PATH = env('NAS_PRIVATE_KEY_PATH')


@contextmanager
def nas_connection():
    transport = paramiko.Transport((NAS_HOST, NAS_SFTP_PORT))
    try:
        private_key = paramiko.RSAKey(filename=PRIVATE_KEY_PATH)
        transport.connect(username=NAS_USERNAME, pkey=private_key)
        with paramiko.SFTPClient.from_transport(transport) as sftp:
            logger.debug("Connected to NAS %s", NAS_HOST)
            yield sftp
    finally:
        transport.close()