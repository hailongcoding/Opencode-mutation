# Shared helpers for the launcher's release updater.
# Dot-source this file; it only defines functions and two read-only lists.
# It never writes to the console and never changes global state.

$script:UpdateTextExtensions = @(
    ".md", ".py", ".ps1", ".psm1", ".psd1", ".cmd", ".bat", ".json",
    ".txt", ".yml", ".yaml", ".toml", ".ini", ".cfg", ".xml", ".html",
    ".css", ".js", ".ts", ".csv", ".sh"
)
$script:UpdateTextNames = @(
    "VERSION", ".gitignore", ".gitattributes", ".editorconfig",
    "Computer-Use.sh"
)

# ---------------------------------------------------------------- file selection
function Test-UpdateTrackedPath {
    param([string]$RelativePath)
    if (-not $RelativePath) { return $false }
    $p = $RelativePath.Replace("\", "/").Trim()
    while ($p.StartsWith("./")) { $p = $p.Substring(2) }
    if (-not $p) { return $false }
    if ($p -ieq "manifest.json") { return $false }
    if ($p -match '(^|/)(\.git|\.runtime|vendor|logs|__pycache__|dist)(/|$)') { return $false }
    if ($p -match '\.(pyc|pyo|new)$') { return $false }
    if ($p -match '(^|/)\.DS_Store$') { return $false }
    return $true
}

function Get-UpdateTrackedPaths {
    param([string]$Root)
    $paths = New-Object System.Collections.Generic.List[string]
    $git = Get-Command git -CommandType Application -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if ($git -and (Test-Path -LiteralPath (Join-Path $Root ".git"))) {
        $previous = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        try {
            $lines = @(& $git.Source -C $Root ls-files 2>$null)
            $code = $LASTEXITCODE
        } finally {
            $ErrorActionPreference = $previous
        }
        if ($code -eq 0) {
            foreach ($line in $lines) {
                $p = ([string]$line).Trim() -replace '\\', '/'
                if (Test-UpdateTrackedPath $p) { $paths.Add($p) }
            }
            if ($paths.Count -gt 0) {
                return @($paths | Sort-Object -Unique)
            }
        }
    }

    # Fallback for a folder without git: the launcher's known layout.
    foreach ($name in @("README.md", "Computer-Use.cmd", "Computer-Use.sh", "VERSION", ".gitignore")) {
        if (Test-Path -LiteralPath (Join-Path $Root $name) -PathType Leaf) {
            $paths.Add($name)
        }
    }
    $scripts = Join-Path $Root "scripts"
    if (Test-Path -LiteralPath $scripts -PathType Container) {
        foreach ($file in Get-ChildItem -LiteralPath $scripts -File) {
            $p = "scripts/" + $file.Name
            if (Test-UpdateTrackedPath $p) { $paths.Add($p) }
        }
    }
    return @($paths | Sort-Object -Unique)
}

# ------------------------------------------------------------------- fingerprints
function Get-UpdateTextPath {
    param([string]$RelativePath)
    $leaf = [IO.Path]::GetFileName($RelativePath)
    foreach ($name in $script:UpdateTextNames) {
        if ($leaf -ieq $name) { return $true }
    }
    $ext = [IO.Path]::GetExtension($leaf)
    if (-not $ext) { return $false }
    return ($script:UpdateTextExtensions -contains $ext.ToLowerInvariant())
}

function Get-UpdateSha256 {
    param([byte[]]$Bytes)
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        $hash = $sha.ComputeHash($Bytes)
        return (($hash | ForEach-Object { $_.ToString("x2") }) -join "")
    } finally {
        $sha.Dispose()
    }
}

function Get-UpdateNormalizedBytes {
    param([byte[]]$Bytes, [string]$RelativePath)
    if (-not (Get-UpdateTextPath $RelativePath)) { return ,$Bytes }
    $offset = 0
    if ($Bytes.Length -ge 3 -and $Bytes[0] -eq 0xEF -and
        $Bytes[1] -eq 0xBB -and $Bytes[2] -eq 0xBF) {
        $offset = 3
    }
    $text = [Text.Encoding]::UTF8.GetString($Bytes, $offset, $Bytes.Length - $offset)
    $text = $text.Replace("`r`n", "`n").Replace("`r", "`n")
    return ,([Text.Encoding]::UTF8.GetBytes($text))
}

function Get-UpdateFingerprint {
    param([string]$Path, [string]$RelativePath)
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return $null }
    $raw = [IO.File]::ReadAllBytes($Path)
    $bytes = Get-UpdateNormalizedBytes -Bytes $raw -RelativePath $RelativePath
    return [pscustomobject]@{
        sha256 = (Get-UpdateSha256 $bytes)
        size   = [int64]$bytes.Length
    }
}

function Test-UpdateEqual {
    param([object]$Left, [object]$Right)
    if (-not $Left -or -not $Right) { return $false }
    if ($Left.sha256 -ne $Right.sha256) { return $false }
    if ($Left.size -ge 0 -and $Right.size -ge 0 -and $Left.size -ne $Right.size) {
        return $false
    }
    return $true
}

# ----------------------------------------------------------------------- versions
function Format-UpdateVersion {
    param([string]$Version)
    if (-not $Version) { return "" }
    return ($Version.Trim() -replace '^[vV]', '')
}

function Test-UpdateNewer {
    param([string]$Candidate, [string]$Current)
    $aText = Format-UpdateVersion $Candidate
    $bText = Format-UpdateVersion $Current
    if (-not $aText) { return $false }
    if (-not $bText) { return $true }
    $a = New-Object System.Version
    $b = New-Object System.Version
    $aOk = [version]::TryParse(($aText -split '-')[0], [ref]$a)
    $bOk = [version]::TryParse(($bText -split '-')[0], [ref]$b)
    if ($aOk -and $bOk) { return ($a -gt $b) }
    return ($aText -ne $bText)
}

# ----------------------------------------------------------------------- manifest
function New-UpdateManifest {
    param(
        [string]$Root,
        [string]$Version,
        [string]$Repo,
        [string[]]$Paths
    )
    if (-not $Paths -or $Paths.Count -eq 0) {
        $Paths = Get-UpdateTrackedPaths $Root
    }
    $files = [ordered]@{}
    foreach ($rel in $Paths) {
        $p = $rel -replace '\\', '/'
        if (-not (Test-UpdateTrackedPath $p)) { continue }
        $full = Join-Path $Root ($p -replace '/', [IO.Path]::DirectorySeparatorChar)
        $fp = Get-UpdateFingerprint -Path $full -RelativePath $p
        if (-not $fp) { continue }
        $files[$p] = [ordered]@{ sha256 = $fp.sha256; size = $fp.size }
    }
    return [ordered]@{
        manifestVersion = 1
        version         = (Format-UpdateVersion $Version)
        repo            = $Repo
        generated       = [DateTime]::UtcNow.ToString("yyyy-MM-ddTHH:mm:ssZ")
        files           = $files
    }
}

function Read-UpdateManifest {
    param([string]$Path)
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return $null }
    try {
        $obj = (Get-Content -LiteralPath $Path -Raw -Encoding UTF8) | ConvertFrom-Json
    } catch {
        return $null
    }
    if (-not $obj) { return $null }
    if (-not ($obj.PSObject.Properties.Name -contains "files")) { return $null }

    $files = @{}
    foreach ($prop in $obj.files.PSObject.Properties) {
        $key = ([string]$prop.Name).Replace("\", "/")
        $value = $prop.Value
        $sha = ""
        $size = [int64]-1
        if ($value -is [string]) {
            $sha = [string]$value
        } elseif ($value) {
            $sha = [string]$value.sha256
            if ($null -ne $value.size) { $size = [int64]$value.size }
        }
        if ($sha) {
            $files[$key] = [pscustomobject]@{
                sha256 = $sha.ToLowerInvariant()
                size   = $size
            }
        }
    }
    if ($files.Count -eq 0) { return $null }

    $version = ""
    if ($obj.version) { $version = [string]$obj.version }
    $repo = ""
    if ($obj.repo) { $repo = [string]$obj.repo }
    $generated = ""
    if ($obj.generated) { $generated = [string]$obj.generated }
    return [pscustomobject]@{
        manifestVersion = 1
        version         = $version
        repo            = $repo
        generated       = $generated
        files           = $files
    }
}

function Get-UpdateFileMap {
    param([object]$Files)
    $map = @{}
    if (-not $Files) { return $map }
    if ($Files -is [System.Collections.IDictionary]) {
        foreach ($key in $Files.Keys) { $map[[string]$key] = $Files[$key] }
    } else {
        foreach ($prop in $Files.PSObject.Properties) {
            $map[[string]$prop.Name] = $prop.Value
        }
    }
    return $map
}

function Get-UpdateLocalChanges {
    param(
        [string]$Root,
        [object]$BaselineFiles
    )
    $baseline = Get-UpdateFileMap $BaselineFiles
    $modified = New-Object System.Collections.ArrayList
    $missing = New-Object System.Collections.ArrayList
    foreach ($rel in ($baseline.Keys | Sort-Object)) {
        $p = $rel -replace '\\', '/'
        $full = Join-Path $Root ($p -replace '/', [IO.Path]::DirectorySeparatorChar)
        $fp = Get-UpdateFingerprint -Path $full -RelativePath $p
        if (-not $fp) {
            [void]$missing.Add($p)
        } elseif (-not (Test-UpdateEqual $fp $baseline[$p])) {
            [void]$modified.Add($p)
        }
    }
    return [pscustomobject]@{
        Modified = @($modified.ToArray())
        Missing  = @($missing.ToArray())
        Total    = $modified.Count + $missing.Count
    }
}

# Save the user's edited files outside the release tree. This is a plain
# timestamped backup, not a version of the launcher and not a new release.
function Backup-UpdateLocalChanges {
    param(
        [string]$Root,
        [string]$BackupRoot,
        [object]$Changes
    )
    $modified = @()
    if ($Changes -and $Changes.Modified) { $modified = @($Changes.Modified) }
    if ($modified.Count -eq 0) {
        return [pscustomobject]@{ Path = ""; Files = @() }
    }

    $base = Join-Path $BackupRoot "local-modifications"
    $stamp = [DateTime]::UtcNow.ToString("yyyyMMdd-HHmmss")
    $dir = Join-Path $base $stamp
    $suffix = 1
    while (Test-Path -LiteralPath $dir) {
        $dir = Join-Path $base ("$stamp-" + $suffix)
        $suffix++
    }
    New-Item -ItemType Directory -Force -Path $dir | Out-Null

    $files = New-Object System.Collections.Generic.List[string]
    foreach ($rel in $modified) {
        $p = ([string]$rel) -replace '\\', '/'
        $src = Join-Path $Root ($p -replace '/', [IO.Path]::DirectorySeparatorChar)
        if (-not (Test-Path -LiteralPath $src -PathType Leaf)) { continue }
        Backup-UpdateTreeFile -Source $src -BackupRoot $dir -RelativePath $p
        $files.Add($p)
    }
    return [pscustomobject]@{
        Path  = $dir
        Files = @($files.ToArray())
    }
}

# Make the tracked tree match one verified release exactly. Untracked user
# files are never touched; files removed upstream are removed only after the
# caller has backed up any local edits.
function Restore-UpdateReleaseFiles {
    param(
        [string]$Root,
        [string]$ReleaseRoot,
        [object]$NewFiles,
        [object]$PreviousFiles
    )
    $new = Get-UpdateFileMap $NewFiles
    $previous = Get-UpdateFileMap $PreviousFiles
    $result = [pscustomobject]@{
        Restored  = 0
        Removed   = 0
        Unchanged = 0
        Errors    = @()
    }
    $errors = New-Object System.Collections.Generic.List[string]

    foreach ($rel in ($new.Keys | Sort-Object)) {
        $p = $rel -replace '\\', '/'
        $src = Join-Path $ReleaseRoot ($p -replace '/', [IO.Path]::DirectorySeparatorChar)
        $dst = Join-Path $Root ($p -replace '/', [IO.Path]::DirectorySeparatorChar)
        try {
            $local = Get-UpdateFingerprint -Path $dst -RelativePath $p
            if (Test-UpdateEqual $local $new[$p]) {
                $result.Unchanged++
                continue
            }
            Copy-UpdateTreeFile -Source $src -Destination $dst
            $result.Restored++
        } catch {
            $errors.Add("restore $($p): $($_.Exception.Message)")
        }
    }

    foreach ($rel in ($previous.Keys | Sort-Object)) {
        $p = $rel -replace '\\', '/'
        if ($new.ContainsKey($p)) { continue }
        $dst = Join-Path $Root ($p -replace '/', [IO.Path]::DirectorySeparatorChar)
        if (-not (Test-Path -LiteralPath $dst -PathType Leaf)) { continue }
        try {
            Remove-Item -LiteralPath $dst -Force -ErrorAction Stop
            $result.Removed++
        } catch {
            $errors.Add("remove $($p): $($_.Exception.Message)")
        }
    }

    $result.Errors = $errors.ToArray()
    return $result
}

# --------------------------------------------------------------------------- plan
function Get-UpdatePlan {
    param(
        [string]$Root,
        [object]$BaselineFiles,
        [object]$NewFiles
    )
    $baseline = Get-UpdateFileMap $BaselineFiles
    $new = Get-UpdateFileMap $NewFiles
    $plan = [pscustomobject]@{
        Replace  = New-Object System.Collections.ArrayList
        Add      = New-Object System.Collections.ArrayList
        Restore  = New-Object System.Collections.ArrayList
        Keep     = New-Object System.Collections.ArrayList
        Conflict = New-Object System.Collections.ArrayList
        Delete   = New-Object System.Collections.ArrayList
        Current  = New-Object System.Collections.ArrayList
        Removed  = New-Object System.Collections.ArrayList
        Backup   = New-Object System.Collections.ArrayList
    }

    $all = @{}
    foreach ($key in $baseline.Keys) { $all[$key] = $true }
    foreach ($key in $new.Keys) { $all[$key] = $true }

    foreach ($rel in ($all.Keys | Sort-Object)) {
        $p = $rel -replace '\\', '/'
        $full = Join-Path $Root ($p -replace '/', [IO.Path]::DirectorySeparatorChar)
        $local = Get-UpdateFingerprint -Path $full -RelativePath $p
        $b = $null
        if ($baseline.ContainsKey($p)) { $b = $baseline[$p] }
        $n = $null
        if ($new.ContainsKey($p)) { $n = $new[$p] }
        $entry = [pscustomobject]@{
            path     = $p
            local    = $local
            baseline = $b
            new      = $n
        }

        if ($n -and (Test-UpdateEqual $local $n)) {
            [void]$plan.Current.Add($entry)
        } elseif ($n -and -not $b) {
            if ($local) {
                [void]$plan.Backup.Add($entry)
                [void]$plan.Add.Add($entry)
            } else {
                [void]$plan.Add.Add($entry)
            }
        } elseif ($n -and $b) {
            if (-not $local) {
                [void]$plan.Restore.Add($entry)
            } elseif (Test-UpdateEqual $local $b) {
                [void]$plan.Replace.Add($entry)
            } elseif (-not (Test-UpdateEqual $n $b)) {
                [void]$plan.Conflict.Add($entry)
            } else {
                [void]$plan.Keep.Add($entry)
            }
        } elseif (-not $n -and $b) {
            if (-not $local) {
                [void]$plan.Removed.Add($entry)
            } elseif (Test-UpdateEqual $local $b) {
                [void]$plan.Delete.Add($entry)
            } else {
                [void]$plan.Keep.Add($entry)
            }
        }
    }
    return $plan
}

# -------------------------------------------------------------------------- apply
function Copy-UpdateTreeFile {
    param([string]$Source, [string]$Destination)
    $parent = Split-Path -Parent $Destination
    if ($parent -and -not (Test-Path -LiteralPath $parent -PathType Container)) {
        New-Item -ItemType Directory -Force -Path $parent | Out-Null
    }
    $temp = $Destination + ".update-tmp"
    Remove-Item -LiteralPath $temp -Force -ErrorAction SilentlyContinue
    try {
        Copy-Item -LiteralPath $Source -Destination $temp -Force
        Move-Item -LiteralPath $temp -Destination $Destination -Force
    } catch {
        Remove-Item -LiteralPath $temp -Force -ErrorAction SilentlyContinue
        throw
    }
}

function Backup-UpdateTreeFile {
    param([string]$Source, [string]$BackupRoot, [string]$RelativePath)
    $dest = Join-Path $BackupRoot ($RelativePath -replace '/', [IO.Path]::DirectorySeparatorChar)
    Copy-UpdateTreeFile -Source $Source -Destination $dest
}

function Invoke-UpdatePlan {
    param(
        [object]$Plan,
        [string]$Root,
        [string]$NewRoot,
        [string]$BackupRoot,
        [string]$Version
    )
    $result = [pscustomobject]@{
        Replaced  = 0
        Added     = 0
        Restored  = 0
        Kept      = @($Plan.Keep).Count
        Conflicts = 0
        Deleted   = 0
        BackedUp  = 0
        Errors    = @()
    }
    $errors = New-Object System.Collections.Generic.List[string]
    $backupFailed = @{}

    foreach ($entry in @($Plan.Backup)) {
        $src = Join-Path $Root ($entry.path -replace '/', [IO.Path]::DirectorySeparatorChar)
        try {
            Backup-UpdateTreeFile -Source $src -BackupRoot $BackupRoot -RelativePath $entry.path
            $result.BackedUp++
        } catch {
            $backupFailed[$entry.path] = $true
            $errors.Add("backup $($entry.path): $($_.Exception.Message)")
        }
    }

    foreach ($entry in @($Plan.Replace)) {
        $src = Join-Path $NewRoot ($entry.path -replace '/', [IO.Path]::DirectorySeparatorChar)
        $dst = Join-Path $Root ($entry.path -replace '/', [IO.Path]::DirectorySeparatorChar)
        try {
            Copy-UpdateTreeFile -Source $src -Destination $dst
            $result.Replaced++
        } catch {
            $errors.Add("replace $($entry.path): $($_.Exception.Message)")
        }
    }

    foreach ($entry in @($Plan.Restore)) {
        $src = Join-Path $NewRoot ($entry.path -replace '/', [IO.Path]::DirectorySeparatorChar)
        $dst = Join-Path $Root ($entry.path -replace '/', [IO.Path]::DirectorySeparatorChar)
        try {
            Copy-UpdateTreeFile -Source $src -Destination $dst
            $result.Restored++
        } catch {
            $errors.Add("restore $($entry.path): $($_.Exception.Message)")
        }
    }

    foreach ($entry in @($Plan.Add)) {
        if ($backupFailed.ContainsKey($entry.path)) { continue }
        $src = Join-Path $NewRoot ($entry.path -replace '/', [IO.Path]::DirectorySeparatorChar)
        $dst = Join-Path $Root ($entry.path -replace '/', [IO.Path]::DirectorySeparatorChar)
        try {
            Copy-UpdateTreeFile -Source $src -Destination $dst
            $result.Added++
        } catch {
            $errors.Add("add $($entry.path): $($_.Exception.Message)")
        }
    }

    foreach ($entry in @($Plan.Conflict)) {
        $src = Join-Path $NewRoot ($entry.path -replace '/', [IO.Path]::DirectorySeparatorChar)
        $dst = (Join-Path $Root ($entry.path -replace '/', [IO.Path]::DirectorySeparatorChar)) + ".new"
        try {
            Copy-UpdateTreeFile -Source $src -Destination $dst
            $result.Conflicts++
        } catch {
            $errors.Add("conflict $($entry.path): $($_.Exception.Message)")
        }
    }

    foreach ($entry in @($Plan.Delete)) {
        $dst = Join-Path $Root ($entry.path -replace '/', [IO.Path]::DirectorySeparatorChar)
        try {
            Remove-Item -LiteralPath $dst -Force -ErrorAction Stop
            $result.Deleted++
        } catch {
            $errors.Add("delete $($entry.path): $($_.Exception.Message)")
        }
    }

    $result.Errors = $errors.ToArray()
    return $result
}

# ------------------------------------------------------------------ release bundle
function Set-ReleaseZipUnixPermissions {
    param([string]$ZipPath)
    # .NET's ZipArchive marks every entry as MS-DOS on Windows, even when
    # ExternalAttributes holds a Unix mode. Info-ZIP unzip on Linux then ignores
    # the mode and extracts Computer-Use.sh without its executable bit. Rewrite
    # only the central directory metadata in place (sizes and offsets are
    # unchanged, so all hashes remain valid): origin = Unix, regular files 0644,
    # shell scripts 0755.
    $bytes = [IO.File]::ReadAllBytes($ZipPath)
    $minimum = [Math]::Max(0, $bytes.Length - 65557)
    $eocd = -1
    for ($i = $bytes.Length - 22; $i -ge $minimum; $i--) {
        if ($bytes[$i] -eq 0x50 -and $bytes[$i + 1] -eq 0x4B -and
            $bytes[$i + 2] -eq 0x05 -and $bytes[$i + 3] -eq 0x06) {
            $eocd = $i
            break
        }
    }
    if ($eocd -lt 0) { throw "Release zip has no end-of-central-directory record." }
    $count = [int][BitConverter]::ToUInt16($bytes, $eocd + 10)
    $offset = [long][BitConverter]::ToUInt32($bytes, $eocd + 16)
    for ($n = 0; $n -lt $count; $n++) {
        if ($offset + 46 -gt $bytes.Length -or
            $bytes[$offset] -ne 0x50 -or $bytes[$offset + 1] -ne 0x4B -or
            $bytes[$offset + 2] -ne 0x01 -or $bytes[$offset + 3] -ne 0x02) {
            throw "Release zip central directory entry $n is invalid."
        }
        $nameLength = [int][BitConverter]::ToUInt16($bytes, $offset + 28)
        $extraLength = [int][BitConverter]::ToUInt16($bytes, $offset + 30)
        $commentLength = [int][BitConverter]::ToUInt16($bytes, $offset + 32)
        if ($offset + 46 + $nameLength -gt $bytes.Length) {
            throw "Release zip central directory entry $n is truncated."
        }
        $name = [Text.Encoding]::UTF8.GetString($bytes, [int]$offset + 46, $nameLength)
        $bytes[$offset + 5] = 3   # version made by: host OS = Unix
        $mode = if ($name -match '\.sh$') {
            [Convert]::ToUInt16("100755", 8)
        } else {
            [Convert]::ToUInt16("100644", 8)
        }
        $bytes[$offset + 38] = 0  # no MS-DOS attributes in the low word
        $bytes[$offset + 39] = 0
        [BitConverter]::GetBytes([uint16]$mode).CopyTo($bytes, [int]$offset + 40)
        $offset += 46 + $nameLength + $extraLength + $commentLength
    }
    [IO.File]::WriteAllBytes($ZipPath, $bytes)
}

function New-ReleaseBundle {
    param(
        [string]$Root,
        [string]$Version,
        [string]$Repo,
        [string]$OutputDir,
        [string]$Name = "computer-use"
    )
    $Version = Format-UpdateVersion $Version
    $manifest = New-UpdateManifest -Root $Root -Version $Version -Repo $Repo
    $manifestPath = Join-Path $Root "manifest.json"
    $manifestJson = $manifest | ConvertTo-Json -Depth 8
    [IO.File]::WriteAllText(
        $manifestPath,
        $manifestJson + "`n",
        (New-Object Text.UTF8Encoding($false))
    )

    New-Item -ItemType Directory -Force -Path $OutputDir | Out-Null
    $zipName = "$Name-$Version.zip"
    $zipPath = Join-Path $OutputDir $zipName
    Remove-Item -LiteralPath $zipPath -Force -ErrorAction SilentlyContinue

    # PowerShell 5.1 needs these assemblies explicitly; PowerShell 7 (used by
    # CI on Linux and by pwsh users) may not provide every assembly name.
    foreach ($assembly in @("System.IO.Compression",
                            "System.IO.Compression.FileSystem",
                            "System.IO.Compression.ZipFile")) {
        try { Add-Type -AssemblyName $assembly -ErrorAction Stop } catch {}
    }
    $archive = [IO.Compression.ZipFile]::Open(
        $zipPath, [IO.Compression.ZipArchiveMode]::Create
    )
    try {
        foreach ($rel in $manifest.files.Keys) {
            $full = Join-Path $Root ($rel -replace '/', [IO.Path]::DirectorySeparatorChar)
            [IO.Compression.ZipFileExtensions]::CreateEntryFromFile(
                $archive, $full, $rel,
                [IO.Compression.CompressionLevel]::Optimal
            ) | Out-Null
        }
        [IO.Compression.ZipFileExtensions]::CreateEntryFromFile(
            $archive, $manifestPath, "manifest.json",
            [IO.Compression.CompressionLevel]::Optimal
        ) | Out-Null
    } finally {
        $archive.Dispose()
    }
    Set-ReleaseZipUnixPermissions -ZipPath $zipPath

    $hash = (Get-FileHash -LiteralPath $zipPath -Algorithm SHA256).Hash.ToLowerInvariant()
    $sumsPath = Join-Path $OutputDir "SHA256SUMS"
    [IO.File]::WriteAllText(
        $sumsPath,
        "$hash  $zipName`n",
        [Text.Encoding]::ASCII
    )
    return [pscustomobject]@{
        Zip       = $zipPath
        Manifest  = $manifestPath
        Sha256    = $hash
        Sums      = $sumsPath
        Version   = $Version
        FileCount = $manifest.files.Count
    }
}
