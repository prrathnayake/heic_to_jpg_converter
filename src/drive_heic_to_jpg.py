"""
drive_heic_to_jpg.py
====================

This module provides a command‑line tool for converting HEIC/HEIF photos in a
Google Drive folder to JPEG. It traverses a given Drive folder recursively,
identifies any files with HEIC/HEIF extensions or MIME types, downloads them,
converts them to JPEG using the Pillow and pillow‑heif libraries, and uploads
the converted images back to Drive. You can optionally skip files if a JPEG
already exists, delete the original HEIC files after successful conversion,
run in dry‑run mode to preview what will happen, adjust JPEG quality, and
write converted files into a dedicated subfolder rather than next to the
originals.

Example usage::

    python drive_heic_to_jpg.py --folder "<folder ID or URL>" --skip-existing

See the README.md in the root of this repository for comprehensive
instructions on configuring OAuth credentials, sharing folders with a service
account, and running the tool via Python or Docker.
"""

import argparse
import io
import os
import re
import sys
import time
from typing import Dict, List, Optional, Tuple

from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaIoBaseDownload, MediaFileUpload
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from google.auth.transport.requests import Request

from PIL import Image
import pillow_heif
from tqdm import tqdm


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

# The scopes required for reading and writing Google Drive files. If you only
# need read access, you can reduce the scope. Keep this list in sync with the
# functionality in this script.
SCOPES = ["https://www.googleapis.com/auth/drive"]

# Location where OAuth tokens are stored. The first run will create this file
# after authenticating. Do **NOT** commit this file to version control –
# include it in .gitignore.
TOKEN_FILE = "token.json"

# Expected name of the OAuth client secrets file. See README.md for
# instructions on obtaining this file from Google Cloud Console. Do **NOT**
# commit this file to version control.
CREDENTIALS_FILE = "credentials.json"

# Recognized file extensions and MIME types for HEIC/HEIF images. These
# constants are used to identify candidate files. Some cloud uploads may set
# the MIME type to ``application/octet-stream`` – we therefore also check the
# file extension to confirm.
HEIC_EXTS = (".heic", ".heif")
HEIC_MIMES = {
    "image/heic",
    "image/heif",
    "image/heic-sequence",
    "image/heif-sequence",
    "application/octet-stream",
}

# Google Drive MIME types for folders and shortcuts
FOLDER_MIME = "application/vnd.google-apps.folder"
SHORTCUT_MIME = "application/vnd.google-apps.shortcut"


# ---------------------------------------------------------------------------
# Authentication helpers
# ---------------------------------------------------------------------------

def auth_drive() -> "googleapiclient.discovery.Resource":
    """Authenticate with Google Drive and return a service resource.

    The first call will create a token.json file after prompting the user to
    log in. Subsequent calls reuse the cached token. See the README.md for
    instructions on service account usage if you prefer not to authorize via
    browser.
    """
    creds: Optional[Credentials] = None
    if os.path.exists(TOKEN_FILE):
        creds = Credentials.from_authorized_user_file(TOKEN_FILE, SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if not os.path.exists(CREDENTIALS_FILE):
                print(
                    "ERROR: credentials.json not found. Please follow the setup "
                    "instructions in the README.md to obtain your OAuth client ID.",
                    file=sys.stderr,
                )
                sys.exit(1)
            flow = InstalledAppFlow.from_client_secrets_file(CREDENTIALS_FILE, SCOPES)
            creds = flow.run_local_server(port=0)
        # Save the credentials for the next run
        with open(TOKEN_FILE, "w") as token:
            token.write(creds.to_json())
    # Disable discovery caching to avoid file permissions issues
    return build("drive", "v3", credentials=creds, cache_discovery=False)


# ---------------------------------------------------------------------------
# Utility functions
# ---------------------------------------------------------------------------

def parse_folder_id(id_or_url: str) -> str:
    """Extract a folder ID from a Drive URL or return the provided ID.

    Supports URLs of the form::

        https://drive.google.com/drive/u/0/folders/<folderId>
        https://drive.google.com/drive/folders/<folderId>
        https://drive.google.com/open?id=<folderId>

    If the input does not match any recognized URL pattern, it is returned
    unchanged.
    """
    m = re.search(r"/folders/([a-zA-Z0-9_-]+)", id_or_url)
    if m:
        return m.group(1)
    m = re.search(r"id=([a-zA-Z0-9_-]+)", id_or_url)
    if m:
        return m.group(1)
    return id_or_url


def with_retries(func, *args, **kwargs):
    """Retry certain Drive API calls with exponential backoff.

    Google Drive occasionally returns transient errors such as HTTP 429 or
    5xx responses. This helper retries up to five times with an exponential
    delay. If the error is not recoverable or the maximum attempts are
    exceeded, the exception is propagated.
    """
    delay = 1.0
    attempts = 0
    while True:
        try:
            return func(*args, **kwargs)
        except HttpError as e:
            attempts += 1
            status = getattr(e, "status_code", None) or (
                e.resp.status if hasattr(e, "resp") else None
            )
            if attempts <= 5 and status in (403, 429, 500, 502, 503, 504):
                time.sleep(delay)
                delay = min(delay * 2, 20)
                continue
            raise


def list_children(service, folder_id: str) -> List[Dict]:
    """Return all immediate child items (files and folders) of a folder.

    The returned list includes shortcuts and excludes trashed items. When
    traversing the folder tree, you'll need to resolve shortcuts separately.
    """
    items: List[Dict] = []
    page_token: Optional[str] = None
    while True:
        resp = with_retries(
            service.files().list,
            q=f"'{folder_id}' in parents and trashed = false",
            fields="nextPageToken, files(id,name,mimeType,shortcutDetails,fileExtension,parents)",
            pageToken=page_token,
            supportsAllDrives=True,
            includeItemsFromAllDrives=True,
        ).execute()
        items.extend(resp.get("files", []))
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
    return items


def resolve_shortcut(service, item: Dict) -> Optional[Dict]:
    """Resolve a Drive shortcut to its target file or folder.

    Returns the metadata of the target file/folder or None if the item is not
    a shortcut or the target cannot be resolved.
    """
    sc = item.get("shortcutDetails")
    if not sc:
        return None
    target_id = sc.get("targetId")
    if not target_id:
        return None
    resp = with_retries(
        service.files().get,
        fileId=target_id,
        fields="id,name,mimeType,parents,fileExtension",
        supportsAllDrives=True,
    ).execute()
    return resp


def is_heic_like(item: Dict) -> bool:
    """Return True if the Drive item appears to be a HEIC/HEIF image.

    Checks both MIME type and file extension.
    """
    name = item.get("name", "").lower()
    ext = item.get("fileExtension", "")
    mime = item.get("mimeType", "")
    if mime in HEIC_MIMES and (
        name.endswith(HEIC_EXTS) or ext.lower() in ("heic", "heif")
    ):
        return True
    if name.endswith(HEIC_EXTS):
        return True
    return False


def download_bytes(service, file_id: str) -> bytes:
    """Download a Drive file and return its contents as bytes."""
    req = service.files().get_media(fileId=file_id, supportsAllDrives=True)
    buf = io.BytesIO()
    downloader = MediaIoBaseDownload(buf, req)
    done = False
    while not done:
        status, done = with_retries(downloader.next_chunk)
    return buf.getvalue()


def upload_jpg(service, parent_id: str, jpg_path: str, jpg_name: str) -> Dict:
    """Upload a JPEG file to Drive under ``parent_id``.

    Returns the metadata of the newly created file.
    """
    media = MediaFileUpload(jpg_path, mimetype="image/jpeg", resumable=True)
    body = {"name": jpg_name, "parents": [parent_id], "mimeType": "image/jpeg"}
    file = with_retries(
        service.files().create,
        body=body,
        media_body=media,
        fields="id,name,parents,mimeType",
        supportsAllDrives=True,
    ).execute()
    return file


def convert_heic_bytes_to_jpg_bytes(heic_data: bytes, quality: int = 92) -> bytes:
    """Convert HEIC/HEIF data to JPEG bytes using Pillow and pillow‑heif.

    The EXIF metadata is preserved if present. ``quality`` controls the JPEG
    compression quality (1–95). The default of 92 provides a good balance of
    file size and image fidelity.
    """
    # pillow‑heif registers a HEIF opener for PIL
    pillow_heif.register_heif_opener()
    img = Image.open(io.BytesIO(heic_data))
    exif = img.info.get("exif", b"")
    out = io.BytesIO()
    img.convert("RGB").save(out, format="JPEG", quality=quality, exif=exif, optimize=True)
    return out.getvalue()


def file_exists_with_name(service, parent_id: str, name: str) -> bool:
    """Check if a file with ``name`` exists under ``parent_id`` (case‑sensitive)."""
    safe_name = name.replace("'", "\\'")
    q = f"name = '{safe_name}' and '{parent_id}' in parents and trashed = false"
    resp = with_retries(
        service.files().list,
        q=q,
        fields="files(id)",
        pageSize=1,
        supportsAllDrives=True,
        includeItemsFromAllDrives=True,
    ).execute()
    return len(resp.get("files", [])) > 0


def delete_file(service, file_id: str) -> None:
    """Delete a file from Drive."""
    with_retries(service.files().delete, fileId=file_id, supportsAllDrives=True).execute()


def ensure_subfolder(
    service: "googleapiclient.discovery.Resource", parent_id: str, folder_name: str
) -> str:
    """Ensure a subfolder exists under ``parent_id`` and return its ID.

    If a folder with ``folder_name`` already exists under ``parent_id`` (and is
    not trashed), its ID is returned. Otherwise a new folder is created.
    """
    safe_name = folder_name.replace("'", "\\'")
    q = f"name = '{safe_name}' and '{parent_id}' in parents and mimeType = '{FOLDER_MIME}' and trashed = false"
    resp = with_retries(
        service.files().list,
        q=q,
        fields="files(id,name)",
        pageSize=1,
        supportsAllDrives=True,
        includeItemsFromAllDrives=True,
    ).execute()
    files = resp.get("files", [])
    if files:
        return files[0]["id"]
    # Create the folder
    body = {
        "name": folder_name,
        "mimeType": FOLDER_MIME,
        "parents": [parent_id],
    }
    folder = with_retries(
        service.files().create,
        body=body,
        fields="id,name",
        supportsAllDrives=True,
    ).execute()
    return folder["id"]


def process_folder(
    service: "googleapiclient.discovery.Resource",
    folder_id: str,
    dry_run: bool,
    delete_original: bool,
    skip_existing: bool,
    quality: int,
    output_subfolder: Optional[str] = None,
) -> None:
    """Recursively process a Drive folder and convert HEIC/HEIF images to JPEG.

    ``dry_run``: If True, the script only reports actions without uploading or
    deleting files.
    ``delete_original``: If True, delete the HEIC file after successful JPEG
    upload.
    ``skip_existing``: If True, skip conversion when a JPEG with the target
    name already exists.
    ``quality``: JPEG quality (1–95).
    ``output_subfolder``: If provided, JPEGs are uploaded into this subfolder
    under each folder processed. If the subfolder does not exist, it will be
    created. When omitted, JPEGs are written alongside the originals.
    """
    # Use a stack for depth‑first traversal of subfolders
    stack: List[str] = [folder_id]
    # Cache for created subfolders: mapping of (folder_id) -> subfolder_id
    subfolder_cache: Dict[str, str] = {}

    total_converted = 0
    total_skipped = 0
    total_seen = 0

    with tqdm(desc="Scanning folders", unit="folder") as bar:
        while stack:
            cur = stack.pop()
            children = list_children(service, cur)
            # enqueue subfolders and shortcuts pointing to folders
            for item in children:
                mime = item.get("mimeType", "")
                if mime == FOLDER_MIME:
                    stack.append(item["id"])
                elif mime == SHORTCUT_MIME:
                    target = resolve_shortcut(service, item)
                    if target and target.get("mimeType") == FOLDER_MIME:
                        stack.append(target["id"])

            # handle files
            for item in children:
                total_seen += 1
                mime = item.get("mimeType", "")
                candidate: Optional[Dict] = None

                if mime == SHORTCUT_MIME:
                    target = resolve_shortcut(service, item)
                    if target and target.get("mimeType") != FOLDER_MIME:
                        candidate = target
                else:
                    candidate = item

                if not candidate or candidate.get("mimeType") == FOLDER_MIME:
                    continue

                # Skip non‑HEIC files
                if not is_heic_like(candidate):
                    continue

                file_id = candidate["id"]
                file_name = candidate.get("name") or ""
                # Determine parent folder ID for the HEIC; try candidate first then fallback to original item
                parent_ids = candidate.get("parents", []) or item.get("parents", [])
                parent_id = parent_ids[0] if parent_ids else cur

                # Determine target folder ID for the JPEG: either same folder or user‑specified subfolder
                target_parent_id = parent_id
                if output_subfolder:
                    if parent_id not in subfolder_cache:
                        subfolder_cache[parent_id] = ensure_subfolder(
                            service, parent_id, output_subfolder
                        )
                    target_parent_id = subfolder_cache[parent_id]

                jpg_name = re.sub(r"\.(heic|heif)$", ".jpg", file_name, flags=re.IGNORECASE)
                if skip_existing and file_exists_with_name(service, target_parent_id, jpg_name):
                    total_skipped += 1
                    tqdm.write(f"Skip (exists): {jpg_name}")
                    continue

                tqdm.write(f"Convert: {file_name}  →  {jpg_name}")

                if dry_run:
                    total_converted += 1
                    continue

                # Download → Convert → Upload
                data = download_bytes(service, file_id)
                jpg_bytes = convert_heic_bytes_to_jpg_bytes(data, quality=quality)

                # Write to temporary file on disk for uploading via MediaFileUpload
                tmp_path = f"__tmp_{file_id}.jpg"
                with open(tmp_path, "wb") as f:
                    f.write(jpg_bytes)
                try:
                    upload_jpg(service, target_parent_id, tmp_path, jpg_name)
                finally:
                    try:
                        os.remove(tmp_path)
                    except OSError:
                        pass

                if delete_original:
                    delete_file(service, file_id)
                    tqdm.write(f"Deleted original: {file_name}")

                total_converted += 1

            bar.update(1)

    print("\nDone.")
    print(f"Seen: {total_seen}  |  Converted: {total_converted}  |  Skipped: {total_skipped}")


# ---------------------------------------------------------------------------
# Main function and argument parsing
# ---------------------------------------------------------------------------

def main(argv: Optional[List[str]] = None) -> None:
    """Entry point for command‑line execution."""
    parser = argparse.ArgumentParser(
        description="Recursively convert HEIC/HEIF photos in a Google Drive folder to JPEG.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--folder",
        required=True,
        help="Google Drive folder ID or URL to scan. All subfolders will be traversed recursively.",
    )
    parser.add_argument(
        "--delete-original",
        action="store_true",
        help="Delete original HEIC/HEIF files after successful JPEG upload.",
    )
    parser.add_argument(
        "--skip-existing",
        action="store_true",
        help="Skip conversion if a JPEG with the same name already exists in the target folder.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print actions that would be taken without performing uploads or deletions.",
    )
    parser.add_argument(
        "--quality",
        type=int,
        default=92,
        metavar="Q",
        help="JPEG quality (1–95). Higher values give better quality and larger files.",
    )
    parser.add_argument(
        "--output-subfolder",
        type=str,
        default=None,
        metavar="NAME",
        help=(
            "Name of a subfolder in which to write converted JPEGs. "
            "If omitted, JPEGs are stored alongside the originals. "
            "The subfolder is created under each folder if needed."
        ),
    )

    args = parser.parse_args(argv)
    folder_id = parse_folder_id(args.folder)
    service = auth_drive()
    process_folder(
        service=service,
        folder_id=folder_id,
        dry_run=args.dry_run,
        delete_original=args.delete_original,
        skip_existing=args.skip_existing,
        quality=args.quality,
        output_subfolder=args.output_subfolder,
    )


if __name__ == "__main__":
    main()