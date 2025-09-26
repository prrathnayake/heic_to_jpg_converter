<#
.SYNOPSIS
    Run the converter in dry‑run mode on a specified Drive folder.

DESCRIPTION
    This script runs the ``drive_heic_to_jpg.py`` tool with ``--dry‑run`` so
    that no files are uploaded or deleted. Provide the Drive folder ID or URL
    as the first argument.

USAGE
    .\run_dry_run.ps1 <folderIdOrUrl>
#>

param(
    [Parameter(Mandatory = $true)]
    [string]$Folder
)

python src/drive_heic_to_jpg.py --folder $Folder --dry-run