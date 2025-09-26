<#
.SYNOPSIS
    Convert HEIC/HEIF photos to JPEG and keep the originals.

DESCRIPTION
    Runs ``drive_heic_to_jpg.py`` with the ``--skip-existing`` flag so that
    already converted JPEGs are not overwritten. Provide the Drive folder ID
    or URL as the first argument.

USAGE
    .\run_convert_keep.ps1 <folderIdOrUrl>
#>

param(
    [Parameter(Mandatory = $true)]
    [string]$Folder
)

python src/drive_heic_to_jpg.py --folder $Folder --skip-existing