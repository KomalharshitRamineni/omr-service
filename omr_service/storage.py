"""Where jobs live: blobs (files by name) and a queue of messages, in Azure Storage when STORAGE_ACCOUNT is
set, otherwise in a local folder with the same behaviour (tests and local runs)."""

import os
import time
import uuid
from dataclasses import dataclass
from pathlib import Path


@dataclass
class Message:
    id: str
    text: str
    dequeue_count: int  # 1 on the first delivery
    receipt: object  # what the backend needs to extend or delete it


class AzureStore:
    """Signs in with DefaultAzureCredential: the managed identity in Azure (AZURE_CLIENT_ID), `az login` locally."""

    def __init__(self, settings):
        from azure.identity import DefaultAzureCredential
        from azure.storage.blob import BlobServiceClient
        from azure.storage.queue import QueueClient

        credential = DefaultAzureCredential()
        account = settings.storage_account
        self._blobs = BlobServiceClient(f"https://{account}.blob.core.windows.net", credential) \
            .get_container_client(settings.blob_container)
        self._queue = QueueClient(f"https://{account}.queue.core.windows.net", settings.queue_name,
                                  credential=credential)
        self._warm = QueueClient(f"https://{account}.queue.core.windows.net", settings.warm_queue_name,
                                 credential=credential) if settings.warm_queue_name else None

    def put(self, name, data, content_type="application/octet-stream"):
        from azure.storage.blob import ContentSettings
        self._blobs.upload_blob(name, data, overwrite=True, content_settings=ContentSettings(content_type=content_type))

    def get(self, name):
        from azure.core.exceptions import ResourceNotFoundError
        try:
            return self._blobs.download_blob(name).readall()
        except ResourceNotFoundError:
            return None

    def create(self, name, data=b""):
        """Writes the blob only if it does not exist yet; True if this call wrote it."""
        from azure.core.exceptions import ResourceExistsError
        try:
            self._blobs.upload_blob(name, data, overwrite=False)
            return True
        except ResourceExistsError:
            return False

    def list(self, prefix):
        return [b.name for b in self._blobs.list_blobs(name_starts_with=prefix)]

    def send(self, text):
        self._queue.send_message(text)

    def receive(self, visibility_s):
        for msg in self._queue.receive_messages(max_messages=1, visibility_timeout=visibility_s):
            return Message(msg.id, msg.content, msg.dequeue_count, msg)
        return None

    def extend(self, message, visibility_s):
        updated = self._queue.update_message(message.receipt, visibility_timeout=visibility_s)
        message.receipt.pop_receipt = updated.pop_receipt

    def delete(self, message):
        self._queue.delete_message(message.receipt)

    def queue_length(self):
        return self._queue.get_queue_properties().approximate_message_count

    def send_warm(self, text, ttl_s):
        self._warm.send_message(text, time_to_live=ttl_s)

    def take_warm(self):
        """Takes one message off the warm-up queue; True if there was one."""
        for msg in self._warm.receive_messages(max_messages=1, visibility_timeout=30):
            self._warm.delete_message(msg)
            return True
        return False


def _with_mtime(path):
    try:
        return os.path.getmtime(path), path
    except FileNotFoundError:  # another worker took it while the folder was being read
        return None


class LocalStore:
    """Blobs are files under blobs/. Each message is a file under queue/ named <id>__<deliveries>__<visible at>;
    a receiver claims it by renaming it, which only one process can do."""

    def __init__(self, root):
        self._blobs = Path(root) / "blobs"
        self._queue = Path(root) / "queue"
        self._warm = Path(root) / "warm-queue"  # local warm-up messages do not expire
        self._unsent = Path(root) / "queue-unsent"
        for folder in (self._blobs, self._queue, self._warm, self._unsent):
            folder.mkdir(parents=True, exist_ok=True)

    def put(self, name, data, content_type=None):
        path = self._blobs / name
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_bytes(data)
        tmp.replace(path)

    def get(self, name):
        path = self._blobs / name
        return path.read_bytes() if path.is_file() else None

    def create(self, name, data=b""):
        path = self._blobs / name
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with open(path, "xb") as f:  # fails if it exists, even with another process racing
                f.write(data)
            return True
        except FileExistsError:
            return False

    def list(self, prefix):
        return sorted(str(p.relative_to(self._blobs)) for p in self._blobs.glob(prefix + "*")
                      if p.is_file() and not p.name.endswith(".tmp"))

    def send(self, text):
        path = self._unsent / f"{uuid.uuid4().hex}__0__0"
        path.write_text(text)
        path.rename(self._queue / path.name)  # a worker must not take the file before its text is in it

    def receive(self, visibility_s):
        now = time.time()
        for _, path in sorted(entry for entry in map(_with_mtime, self._queue.iterdir()) if entry):
            msg_id, count, visible_at = path.name.split("__")
            if float(visible_at) > now:
                continue
            claimed = self._queue / f"{msg_id}__{int(count) + 1}__{now + visibility_s}"
            try:
                path.rename(claimed)
            except FileNotFoundError:
                continue  # another worker took it
            return Message(msg_id, claimed.read_text(), int(count) + 1, claimed)
        return None

    def extend(self, message, visibility_s):
        renewed = self._queue / f"{message.id}__{message.dequeue_count}__{time.time() + visibility_s}"
        message.receipt.rename(renewed)
        message.receipt = renewed

    def delete(self, message):
        message.receipt.unlink(missing_ok=True)

    def queue_length(self):
        return sum(1 for _ in self._queue.iterdir())

    def send_warm(self, text, ttl_s):
        (self._warm / uuid.uuid4().hex).write_text(text)

    def take_warm(self):
        for path in sorted(self._warm.iterdir()):
            try:
                path.unlink()  # only one process can remove it
                return True
            except FileNotFoundError:
                continue
        return False


def make_store(settings):
    return AzureStore(settings) if settings.storage_account else LocalStore(settings.store_dir)
