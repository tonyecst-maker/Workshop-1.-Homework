import os
import uuid

from werkzeug.datastructures import FileStorage
from werkzeug.utils import secure_filename


IMAGE_MIME_PREFIX = "image/"


def ensure_upload_dirs(app):
    os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)


def save_uploaded_file(app, uploaded_file: FileStorage):
    original_name = secure_filename(uploaded_file.filename or "attachment")
    extension = os.path.splitext(original_name)[1]
    storage_name = f"{uuid.uuid4().hex}{extension}"
    absolute_path = os.path.join(app.config["UPLOAD_FOLDER"], storage_name)
    uploaded_file.save(absolute_path)
    mime_type = uploaded_file.mimetype or "application/octet-stream"
    is_image = mime_type.startswith(IMAGE_MIME_PREFIX)
    return {
        "storage_name": storage_name,
        "original_name": original_name,
        "absolute_path": absolute_path,
        "mime_type": mime_type,
        "is_image": is_image,
        "file_size": os.path.getsize(absolute_path),
    }


def delete_stored_file(app, storage_name):
    if not storage_name:
        return
    absolute_path = os.path.join(app.config["UPLOAD_FOLDER"], storage_name)
    if os.path.exists(absolute_path):
        os.remove(absolute_path)
