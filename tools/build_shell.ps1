$ErrorActionPreference = 'Stop'

# Rebuild PhotoWallShell.exe from photo_shell.cs.
# All paths are relative to this script so the folder can be moved anywhere.
$toolsDir = $PSScriptRoot
$srcRepo = Split-Path -Parent $toolsDir
$appRoot = Split-Path -Parent $srcRepo
$src = Join-Path $toolsDir 'photo_shell.cs'
$wv2 = Join-Path $srcRepo 'build\wv2probe\lib\net462\Microsoft.Web.WebView2.Core.dll'
$ico = Join-Path $srcRepo 'app\photowall.ico'
$out = Join-Path $appRoot 'run\shell\PhotoWallShell.exe'
$compiler = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'

foreach ($f in @($src, $wv2, $ico, $compiler)) {
    if (-not (Test-Path -LiteralPath $f)) { throw "Missing file: $f" }
}

# Desktop shortcut uses the target exe icon. csc needs /win32icon here,
# otherwise the rebuilt v1.1 shell falls back to the default exe icon.
& $compiler /nologo /platform:x64 /target:winexe `
    /r:System.Drawing.dll /r:System.Core.dll `
    "/win32icon:$ico" "/r:$wv2" "/out:$out" $src
if ($LASTEXITCODE -ne 0) { throw "Compile failed, exit=$LASTEXITCODE" }

Write-Host "Built: $out"
Get-Item -LiteralPath $out | Select-Object FullName, Length, LastWriteTime
