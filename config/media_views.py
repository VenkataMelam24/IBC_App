import mimetypes

from django.contrib.auth.decorators import login_required
from django.core.files.storage import default_storage
from django.http import FileResponse, Http404


@login_required
def private_media(request, name):
    """Serve an uploaded file (e.g. an invoice) to logged-in users only."""
    try:
        handle = default_storage.open(name)
    except Exception as exc:  # noqa: BLE001 - not found or not readable
        raise Http404("File not found.") from exc
    content_type = mimetypes.guess_type(name)[0] or "application/octet-stream"
    return FileResponse(handle, content_type=content_type, filename=name.rsplit("/", 1)[-1])
