HEIC → JPG Converter for Google Drive
=====================================

This project provides a command‑line tool to recursively scan a Google Drive
folder, identify photos in configurable formats (HEIC/HEIF, JPEG, PNG, WebP,
and more) and convert them to a different format of your choice. Converted
images are uploaded back into Drive either alongside the originals or into a
dedicated subfolder. The script preserves EXIF metadata when supported,
handles shared drives and shortcuts, can skip files that already have a
converted counterpart, and optionally deletes the original files once
conversion is complete.

This repository contains everything you need to run the tool locally or
inside a Docker container, along with example wrapper scripts for Windows and
UNIX‑like shells.


Features
--------

* **Recursive traversal:** Processes a Drive folder and all of its
  subfolders, following shortcuts to their targets.
* **Smart detection:** Identifies supported image formats (HEIC/HEIF, JPEG,
  PNG, WebP) by both MIME type and filename extension.
* **Flexible conversion:** Uses Pillow and pillow‑heif to convert between
  formats while preserving EXIF metadata when possible. Configurable quality
  (default 92) for lossy outputs like JPEG and WebP.
* **Format control:** Choose the input formats to scan with `--from-formats`
  and the output format to produce with `--target-format`.
* **Upload & idempotency:** Uploads converted files back into Drive. Optionally
  skip conversion when a file with the target name already exists.
* **Clean‑up:** Optionally delete original files after successful conversion.
* **Subfolder output:** Write converted images into a dedicated subfolder
  within each processed folder instead of next to the originals.
* **Dry‑run mode:** Preview what the script would do without uploading or
  deleting any files.
* **Docker support:** Run the tool in an isolated container without
  installing anything on your host.


Requirements
------------

* **Python 3.9+** – the script has been tested with Python 3.11. You can use
  any recent Python 3.x.
* A Google Cloud project with the **Drive API** enabled.
* Either an **OAuth client** (for personal use) **or a service account** (for
  unattended/automated usage). See below for setup.

> **Security note:** Never commit your `credentials.json`, `token.json` or
> service account key to a public repository. This project includes a
> `.gitignore` that excludes these files by default.


Project structure
-----------------

```
heic_to_jpg_converter/
├── src/
│   └── drive_heic_to_jpg.py    # Main conversion script
├── run_examples/               # Example wrapper scripts for common tasks
│   ├── run_dry_run.sh
│   ├── run_convert_keep.sh
│   ├── run_convert_delete.sh
│   ├── run_dry_run.ps1
│   ├── run_convert_keep.ps1
│   └── run_convert_delete.ps1
├── requirements.txt            # Python dependencies
├── Dockerfile                  # Container recipe
├── README.md                   # This documentation
└── .gitignore                  # Excludes secrets and temporary files
```


Quick start (Python)
--------------------

### 1. Clone the repository

```bash
git clone https://github.com/yourname/heic_to_jpg_converter.git
cd heic_to_jpg_converter
```

### 2. Create and activate a virtual environment

It’s best practice to run Python tools in an isolated environment:

```bash
python -m venv venv
source venv/bin/activate  # On Windows use: venv\Scripts\activate

# Upgrade pip tooling
python -m pip install --upgrade pip wheel setuptools
```

### 3. Install dependencies

```bash
pip install -r requirements.txt
```

### 4. Obtain Google Drive credentials

You can run the script using either a **personal OAuth client** (suitable for
interactive use) or a **service account** (recommended for automated
conversions or when publishing the tool for others).

#### Option A – Personal OAuth

1. Visit the [Google Cloud Console](https://console.cloud.google.com/), create a
   project (or select an existing one).
2. Go to **APIs & Services → Library**, search for **Google Drive API** and
   click **Enable**.
3. Go to **APIs & Services → Credentials → Create credentials → OAuth client ID**.
4. Choose **Desktop app** as the application type and create the client.
5. Download the JSON file and save it as **`credentials.json`** in the
   repository root. Ensure this file is excluded from version control.
6. The first time you run the script it will open a browser window asking you
   to log in and grant access. A `token.json` file will be created to store
   your credentials for subsequent runs.
7. If your OAuth consent screen is in **testing** mode, add your Google
   account under *Test users* on the **OAuth consent screen** page.

#### Option B – Service account (recommended)

For unattended conversions you can use a service account instead of an OAuth
client. Service accounts avoid the unverified‑app warnings and do not require
end‑user authentication.

1. In your Google Cloud project, navigate to **IAM & Admin → Service accounts**.
2. Click **Create service account**, give it a name, and continue with the
   default roles. You do *not* need to assign it project‑wide roles.
3. Go to the service account’s **Keys** tab → **Add key → Create new key → JSON**.
   Save the downloaded file as **`sa_key.json`** in the project root (again,
   this file is sensitive and must be kept private).
4. Share the target Drive folder with the service account’s email address
   (something like `name@project‑id.iam.gserviceaccount.com`) with *Editor*
   permission.
5. Instead of storing a `credentials.json` and interacting via OAuth, modify
   the authentication in `src/drive_heic_to_jpg.py` to use the service account
   credentials. A simple example is provided below. Alternatively you can
   patch the script to accept `--auth service-account --sa-key <path>`.

Example snippet for service account authentication (replace the existing
``auth_drive`` function):

```python
from google.oauth2.service_account import Credentials

SERVICE_ACCOUNT_FILE = "sa_key.json"

def auth_drive() -> "googleapiclient.discovery.Resource":
    creds = Credentials.from_service_account_file(
        SERVICE_ACCOUNT_FILE,
        scopes=SCOPES,
    )
    return build("drive", "v3", credentials=creds, cache_discovery=False)
```

### 5. Run the converter

With your virtual environment active and credentials in place, invoke the
script like so:

```bash
# Preview actions without uploading or deleting anything
python src/drive_heic_to_jpg.py --folder "<FOLDER_ID_OR_URL>" --dry-run

# Convert HEIC images to JPEG (default behaviour)
python src/drive_heic_to_jpg.py --folder "<FOLDER_ID_OR_URL>" --skip-existing

# Convert HEIC and PNG images to WebP while keeping originals
python src/drive_heic_to_jpg.py --folder "<FOLDER_ID_OR_URL>" --from-formats heic png --target-format webp

# Convert, upload and delete originals
python src/drive_heic_to_jpg.py --folder "<FOLDER_ID_OR_URL>" --skip-existing --delete-original

# Convert JPEGs to PNG and store them in a "Converted" subfolder
python src/drive_heic_to_jpg.py --folder "<FOLDER_ID_OR_URL>" --from-formats jpg --target-format png --output-subfolder Converted

# Adjust lossy quality (1–95)
python src/drive_heic_to_jpg.py --folder "<FOLDER_ID_OR_URL>" --target-format webp --quality 85
```

On the first run with OAuth credentials, your browser will open to request
authorization. For service accounts no browser interaction is necessary.


Running with Docker
-------------------

If you prefer not to install Python and dependencies locally, you can build and
run the tool using Docker. Ensure you have Docker installed, then run:

```bash
# Build the container (this only needs to be done once)
docker build -t heic2jpg .

# Interactive usage (using OAuth)
docker run --rm -it \
  -v "${PWD}/credentials.json:/app/credentials.json:ro" \
  -v "${PWD}/token.json:/app/token.json" \
  heic2jpg --folder "<FOLDER_ID_OR_URL>" --skip-existing

# Automated usage with a service account
docker run --rm -it \
  -v "${PWD}/sa_key.json:/app/sa_key.json:ro" \
  heic2jpg --folder "<FOLDER_ID_OR_URL>" --skip-existing --output-subfolder Converted

```

The `-v` flags mount your credential files into the container. When using
OAuth, the container will generate a `token.json` on first run; persist it by
mounting the file into the container as shown above.


Publishing safely
-----------------

When publishing this project to a public repository or sharing it with others:

* **Do not commit secrets.** The `.gitignore` provided in this repository
  excludes `token.json`, `credentials.json`, `sa_key.json` and other temporary
  files. Do not override these rules.
* **Use environment variables or secrets managers** when deploying to CI
  systems rather than storing keys on disk.
* **Keep your dependencies up to date**. The ``requirements.txt`` file pins
  versions known to work at the time of writing. You can loosen these
  constraints or use a dependency management tool such as `pip-tools` or
  `poetry`.
* **Document configuration options**. This README should be sufficient for
  most users, but feel free to expand upon it with troubleshooting tips and
  advanced usage.


License
-------

This project is provided under the **MIT License**. See `LICENSE` for
details. Contributions are welcome!