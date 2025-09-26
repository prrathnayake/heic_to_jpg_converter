"""Google Drive batch image converter.

The script recursively scans a Drive folder, downloads images in supported
formats, converts them with Pillow/pillow-heif, and uploads the converted copy
back to Drive.  Originally it only handled HEIC→JPEG conversions; it now
supports converting between common formats such as HEIC/HEIF, JPEG, PNG, and
WebP.  Users can choose which source formats to process and which target
format to produce, optionally skip already converted items, delete originals,
run in dry-run mode, control quality for lossy outputs, and store converted
files inside a dedicated subfolder.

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
from typing import Dict, List, Optional, Set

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

# Recognized image formats.  Each entry describes the canonical extension,
# MIME types exposed by Google Drive, the Pillow format string, and whether the
# encoder respects the ``quality`` parameter.  ``heic`` is treated as an input
# format (requires pillow-heif) but is not used as an output format by default.
IMAGE_FORMATS: Dict[str, Dict[str, object]] = {
    "jpg": {
        "extensions": [".jpg", ".jpeg"],
        "mimes": {"image/jpeg"},
        "pil_format": "JPEG",
        "mime_out": "image/jpeg",
        "supports_quality": True,
        "supports_exif": True,
    },
    "png": {
        "extensions": [".png"],
        "mimes": {"image/png"},
        "pil_format": "PNG",
        "mime_out": "image/png",
        "supports_quality": False,
        "supports_exif": False,
    },
    "webp": {
        "extensions": [".webp"],
        "mimes": {"image/webp"},
        "pil_format": "WEBP",
        "mime_out": "image/webp",
        "supports_quality": True,
        "supports_exif": False,
    },
    "heic": {
        "extensions": [".heic", ".heif"],
        "mimes": {
            "image/heic",
            "image/heif",
            "image/heic-sequence",
            "image/heif-sequence",
            "application/octet-stream",
        },
        "pil_format": "HEIF",
        "mime_out": "image/heic",
        "supports_quality": True,
        "supports_exif": True,
    },
}

# Map user-provided aliases/extensions to canonical format keys.
FORMAT_ALIASES = {
    "jpeg": "jpg",
    "jpg": "jpg",
    "png": "png",
    "webp": "webp",
    "webpng": "webp",
    "heic": "heic",
    "heif": "heic",
}

DEFAULT_TARGET_FORMAT = "jpg"
DEFAULT_SOURCE_FORMATS: Set[str] = {"heic"}

# Formats that can be emitted as conversion targets.
OUTPUT_FORMATS: Set[str] = {"jpg", "png", "webp"}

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


def normalize_format(value: Optional[str]) -> Optional[str]:
    """Return the canonical format key for ``value`` if supported."""

    if not value:
        return None
    key = value.lower().lstrip(".")
    return FORMAT_ALIASES.get(key)


def argparse_format(value: str) -> str:
    """Argparse helper that validates and normalizes an image format string."""

    fmt = normalize_format(value)
    if not fmt:
        raise argparse.ArgumentTypeError(
            f"Unsupported image format '{value}'. Supported formats: {', '.join(sorted(FORMAT_ALIASES))}."
        )
    return fmt


def infer_drive_item_format(item: Dict) -> Optional[str]:
    """Best-effort detection of a Drive item's image format."""

    ext = item.get("fileExtension")
    fmt = normalize_format(ext)
    if fmt:
        return fmt

    name = item.get("name", "")
    if name:
        _, extension = os.path.splitext(name)
        fmt = normalize_format(extension)
        if fmt:
            return fmt

    mime = item.get("mimeType", "")
    for fmt_key, info in IMAGE_FORMATS.items():
        if mime in info.get("mimes", set()):
            return fmt_key
    return None


def is_supported_source_format(fmt: Optional[str], allowed_formats: Set[str]) -> bool:
    """Return True when ``fmt`` is among the selected source formats."""

    if not fmt:
        return False
    return fmt in allowed_formats


def download_bytes(service, file_id: str) -> bytes:
    """Download a Drive file and return its contents as bytes."""
    req = service.files().get_media(fileId=file_id, supportsAllDrives=True)
    buf = io.BytesIO()
    downloader = MediaIoBaseDownload(buf, req)
    done = False
    while not done:
        status, done = with_retries(downloader.next_chunk)
    return buf.getvalue()


def upload_image(
    service,
    parent_id: str,
    file_path: str,
    file_name: str,
    mime_type: str,
) -> Dict:
    """Upload ``file_path`` to Drive and return the created file metadata."""

    media = MediaFileUpload(file_path, mimetype=mime_type, resumable=True)
    body = {"name": file_name, "parents": [parent_id], "mimeType": mime_type}
    file = with_retries(
        service.files().create,
        body=body,
        media_body=media,
        fields="id,name,parents,mimeType",
        supportsAllDrives=True,
    ).execute()
    return file


def convert_image_bytes(
    data: bytes,
    target_format: str,
    quality: int = 92,
) -> bytes:
    """Convert image ``data`` to ``target_format`` and return the bytes."""

    pillow_heif.register_heif_opener()

    with Image.open(io.BytesIO(data)) as img:
        info = IMAGE_FORMATS[target_format]
        pil_format = info["pil_format"]
        exif = img.info.get("exif")

        img = prepare_image_for_format(img, target_format)

        save_kwargs: Dict[str, object] = {}
        if info.get("supports_quality"):
            save_kwargs["quality"] = quality
            if target_format == "jpg":
                save_kwargs["optimize"] = True
        if info.get("supports_exif") and exif:
            save_kwargs["exif"] = exif
        if target_format == "png":
            save_kwargs.setdefault("compress_level", 9)

        out = io.BytesIO()
        img.save(out, format=pil_format, **save_kwargs)
        return out.getvalue()


def prepare_image_for_format(img: Image.Image, target_format: str) -> Image.Image:
    """Return ``img`` converted to an appropriate mode for ``target_format``."""

    if target_format == "jpg":
        if img.mode in ("RGBA", "LA"):
            background = Image.new("RGB", img.size, (255, 255, 255))
            rgba = img.convert("RGBA")
            alpha = rgba.split()[-1]
            background.paste(rgba, mask=alpha)
            return background
        if img.mode in ("P", "CMYK", "I", "F"):
            return img.convert("RGB")
        if img.mode == "L":
            return img.convert("RGB")
        if img.mode != "RGB":
            return img.convert("RGB")
    elif target_format == "png":
        if img.mode == "P" and "transparency" in img.info:
            return img.convert("RGBA")
        if img.mode not in ("RGB", "RGBA", "L", "LA"):
            return img.convert("RGBA")
    elif target_format == "webp":
        if img.mode not in ("RGB", "RGBA", "L", "LA"):
            return img.convert("RGBA")
    return img


def canonical_extension(fmt: str) -> str:
    """Return the primary file extension for ``fmt`` (including leading dot)."""

    ext = IMAGE_FORMATS[fmt]["extensions"][0]
    return ext if ext.startswith(".") else f".{ext}"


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
    source_formats: Set[str],
    target_format: str,
    output_subfolder: Optional[str] = None,
) -> None:
    """Recursively process a Drive folder and convert matching images.

    ``dry_run``: If True, the script only reports actions without uploading or
    deleting files.
    ``delete_original``: If True, delete the source file after successful
    upload of the converted copy.
    ``skip_existing``: If True, skip conversion when a file with the target
    name already exists.
    ``quality``: Compression quality for lossy outputs (1–95).
    ``source_formats``: Canonical formats that should be converted.
    ``target_format``: Canonical format to produce.
    ``output_subfolder``: If provided, converted images are uploaded into this
    subfolder under each folder processed. If the subfolder does not exist, it
    will be created. When omitted, converted images are written alongside the
    originals.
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

                source_fmt = infer_drive_item_format(candidate)
                if not is_supported_source_format(source_fmt, source_formats):
                    continue

                if source_fmt == target_format:
                    total_skipped += 1
                    tqdm.write(
                        f"Skip (already {target_format.upper()}): {candidate.get('name', '')}"
                    )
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

                target_name = os.path.splitext(file_name)[0] + canonical_extension(target_format)
                if skip_existing and file_exists_with_name(service, target_parent_id, target_name):
                    total_skipped += 1
                    tqdm.write(f"Skip (exists): {target_name}")
                    continue

                tqdm.write(
                    f"Convert ({source_fmt.upper()}→{target_format.upper()}): {file_name}  →  {target_name}"
                )

                if dry_run:
                    total_converted += 1
                    continue

                # Download → Convert → Upload
                data = download_bytes(service, file_id)
                converted_bytes = convert_image_bytes(data, target_format=target_format, quality=quality)

                # Write to temporary file on disk for uploading via MediaFileUpload
                target_ext = canonical_extension(target_format)
                tmp_path = f"__tmp_{file_id}{target_ext}"
                with open(tmp_path, "wb") as f:
                    f.write(converted_bytes)
                try:
                    upload_image(
                        service,
                        target_parent_id,
                        tmp_path,
                        target_name,
                        mime_type=IMAGE_FORMATS[target_format]["mime_out"],
                    )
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
        description="Recursively convert images in a Google Drive folder to another format.",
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
        help="Delete original files after successfully uploading the converted copy.",
    )
    parser.add_argument(
        "--skip-existing",
        action="store_true",
        help="Skip conversion if a file with the target name already exists in the destination folder.",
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
        help="Quality for lossy outputs (1–95). Higher values give better quality and larger files.",
    )
    parser.add_argument(
        "--target-format",
        type=argparse_format,
        default=DEFAULT_TARGET_FORMAT,
        metavar="FMT",
        help=(
            "Image format to produce (e.g. jpg, png, webp). "
            "Defaults to jpg."
        ),
    )
    parser.add_argument(
        "--from-formats",
        type=argparse_format,
        nargs="+",
        metavar="FMT",
        help=(
            "List of source formats to convert (e.g. heic png webp). "
            "Defaults to HEIC/HEIF only."
        ),
    )
    parser.add_argument(
        "--output-subfolder",
        type=str,
        default=None,
        metavar="NAME",
        help=(
            "Name of a subfolder in which to write converted images. "
            "If omitted, converted files are stored alongside the originals. "
            "The subfolder is created under each folder if needed."
        ),
    )

    args = parser.parse_args(argv)
    folder_id = parse_folder_id(args.folder)
    target_format = args.target_format
    if target_format not in OUTPUT_FORMATS:
        parser.error(
            f"Unsupported target format '{args.target_format}'. Choose from: {', '.join(sorted(OUTPUT_FORMATS))}."
        )

    if args.from_formats:
        source_formats = set(args.from_formats)
    else:
        source_formats = set(DEFAULT_SOURCE_FORMATS)

    for fmt in list(source_formats) + [target_format]:
        if fmt not in IMAGE_FORMATS:
            parser.error(f"Format '{fmt}' is not supported by this tool.")

    service = auth_drive()
    process_folder(
        service=service,
        folder_id=folder_id,
        dry_run=args.dry_run,
        delete_original=args.delete_original,
        skip_existing=args.skip_existing,
        quality=args.quality,
        source_formats=source_formats,
        target_format=target_format,
        output_subfolder=args.output_subfolder,
    )


if __name__ == "__main__":
    main()