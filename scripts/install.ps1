param(
    [string]$TargetDir = (Join-Path $env:USERPROFILE ".gemini\config\plugins\context-anchor"),
    [switch]$Uninstall,
    [switch]$Force
)

$ErrorActionPreference = "Stop"

# The same allowlist and preflight apply to refresh, -Force and uninstall.
$ManagedFiles = @(
    "plugin.json", "scripts/common.py", "hooks.json", "config.default.json", "LICENSE", "README.md", "README_EN.md",
    "assets/logo.svg", "rules/AGENTS.md", "skills/context-anchor/SKILL.md",
    "scripts/recall.py", "scripts/continuity.py", "scripts/pre_invocation.py", "scripts/post_tool_use.py",
    "scripts/stop_hook.py", "scripts/ledger_sync.py", "scripts/ledger_tool.py", "scripts/install.ps1", "scripts/install.sh"
)
$ManagedDirs = @("assets", "rules", "scripts", "skills", "skills/context-anchor")

function Get-PlainPluginItem([string]$Path, [bool]$Directory) {
    try {
        $item = Get-Item -LiteralPath $Path -Force -ErrorAction Stop
    } catch [System.Management.Automation.ItemNotFoundException] {
        return $null
    }
    if (($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -or $item.LinkType) {
        throw "Refusing a linked path: $Path"
    }
    if ($item.PSIsContainer -ne $Directory) {
        throw "Unexpected file or directory at: $Path"
    }
    return $item
}

function Assert-PluginDirectoryChain([IO.DirectoryInfo]$Directory) {
    if ($Directory.Parent) { Assert-PluginDirectoryChain $Directory.Parent }
    $null = Get-PlainPluginItem $Directory.FullName $true
}

function Assert-PluginIdentity([string]$Root) {
    $manifest = Join-Path $Root "plugin.json"
    if (-not (Get-PlainPluginItem $manifest $false) -or
        -not (Get-PlainPluginItem (Join-Path $Root "scripts/common.py") $false)) {
        throw "Missing Context Anchor installation markers: $Root"
    }
    $raw = Get-Content -LiteralPath $manifest -Raw -Encoding UTF8
    $plugin = ConvertFrom-Json -InputObject $raw
    if ($raw -notmatch '^\s*\{' -or $plugin.name -isnot [string] -or $plugin.name -cne "context-anchor") {
        throw "Not a Context Anchor installation: $Root"
    }
}

if ([string]::IsNullOrWhiteSpace($TargetDir)) { throw "Specify a plugin directory." }
$RepoRoot = Split-Path -Parent $PSScriptRoot
$target = [IO.DirectoryInfo]::new($ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($TargetDir))
if (-not $target.Parent) { throw "Refusing a filesystem root." }
$TargetDir = $target.FullName.TrimEnd([char[]]"\/")
if ($TargetDir -eq $HOME -or $TargetDir.StartsWith(
        ($RepoRoot + [IO.Path]::DirectorySeparatorChar), [StringComparison]::OrdinalIgnoreCase)) {
    throw "Choose a dedicated plugin directory outside the source tree."
}
for ($source = [IO.DirectoryInfo]::new($RepoRoot); $source; $source = $source.Parent) {
    if ($source.FullName -eq $TargetDir) { throw "Refusing the source directory or its ancestor: $TargetDir" }
}

# Check every path component before reading markers or changing the first file.
foreach ($root in @($RepoRoot, $TargetDir)) {
    Assert-PluginDirectoryChain ([IO.DirectoryInfo]::new($root))
    foreach ($relative in $ManagedDirs) {
        $null = Get-PlainPluginItem (Join-Path $root $relative) $true
    }
    foreach ($relative in $ManagedFiles) {
        $file = Get-PlainPluginItem (Join-Path $root $relative) $false
        if (-not $file -and $root -eq $RepoRoot -and -not $Uninstall) {
            throw "Incomplete plugin package: $relative"
        }
    }
}
Assert-PluginIdentity $RepoRoot
$occupied = $target.Exists -and ($null -ne (Get-ChildItem -LiteralPath $TargetDir -Force | Select-Object -First 1))
if ($occupied) {
    if (Test-Path -LiteralPath (Join-Path $TargetDir ".git")) { throw "Refusing a Git checkout." }
    Assert-PluginIdentity $TargetDir
}

if ($Uninstall) {
    if ($occupied) {
        # Remove the identity markers last. Never delete a directory with contents.
        [array]::Reverse($ManagedFiles)
        foreach ($relative in $ManagedFiles) {
            $file = Get-PlainPluginItem (Join-Path $TargetDir $relative) $false
            if ($file) { [IO.File]::Delete($file.FullName) }
        }
        [array]::Reverse($ManagedDirs)
        foreach ($relative in ($ManagedDirs + @("."))) {
            $dir = Get-PlainPluginItem (Join-Path $TargetDir $relative) $true
            if ($dir -and -not (Get-ChildItem -LiteralPath $dir.FullName -Force | Select-Object -First 1)) {
                [IO.Directory]::Delete($dir.FullName, $false)
            }
        }
    }
    Write-Output "Context Anchor uninstalled. Custom files and persistent hook state were preserved."
    exit 0
}

foreach ($relative in $ManagedDirs) {
    [IO.Directory]::CreateDirectory((Join-Path $TargetDir $relative)) | Out-Null
}
foreach ($relative in $ManagedFiles) {
    [IO.File]::Copy((Join-Path $RepoRoot $relative), (Join-Path $TargetDir $relative), $true)
}

Write-Output "Installed Context Anchor plugin to: $TargetDir"
Write-Output "Open Antigravity Desktop App -> Customizations -> Installed -> Context Anchor to verify."
