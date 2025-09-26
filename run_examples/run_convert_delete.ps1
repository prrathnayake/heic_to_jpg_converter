<#
.SYNOPSIS
    Convert HEIC/HEIF photos to JPEG and delete the originals.

DESCRIPTION
    Runs ``drive_heic_to_jpg.py`` with ``--skip-existing`` and
    ``--delete-original``. Provide the Drive folder ID or URL as the first
    argument.

USAGE
    .\run_convert_delete.ps1 <folderIdOrUrl>
#>

param(
    [Parameter(Mandatory = $true)]
    [string]$Folder
)

python src/drive_heic_to_jpg.py --folder $Folder --skip-existing --delete-original