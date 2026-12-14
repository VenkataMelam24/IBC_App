"""Django file storage on a private Vercel Blob store (uploaded invoices).

Files are private: their URL is an Inventera page (/media/<name>) that checks the user is
logged in and streams the file from Blob. On Vercel the SDK authenticates with the project's
OIDC token and BLOB_STORE_ID; elsewhere BLOB_READ_WRITE_TOKEN works.
"""

import mimetypes

from django.core.files.base import ContentFile
from django.core.files.storage import Storage
from django.urls import reverse
from django.utils.deconstruct import deconstructible
from vercel import blob
from vercel.blob import sync as blob_sync

ACCESS = "private"


@deconstructible
class VercelBlobStorage(Storage):
    def _save(self, name, content):
        if hasattr(content, "seek"):
            content.seek(0)
        data = content.read()
        content_type = getattr(content, "content_type", None) or mimetypes.guess_type(name)[0] or "application/octet-stream"
        # A random suffix keeps names unique, so nothing is ever overwritten.
        result = blob_sync.put_blob(name, data, access=ACCESS, content_type=content_type, add_random_suffix=True)
        return result.pathname

    def get_available_name(self, name, max_length=None):
        return name  # uniqueness comes from Blob's random suffix

    def _open(self, name, mode="rb"):
        result = blob_sync.get_blob(name, access=ACCESS)
        return ContentFile(result.body, name=name)

    def exists(self, name):
        try:
            blob_sync.head_blob(name)
        except blob.BlobNotFoundError:
            return False
        return True

    def delete(self, name):
        if name:
            blob_sync.delete_blob(name)

    def size(self, name):
        return blob_sync.head_blob(name).size

    def url(self, name):
        return reverse("private_media", kwargs={"name": name})
