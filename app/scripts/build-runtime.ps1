# Stages the Python runtime the installer ships: build\runtime\python\
# Downloads the official Windows embeddable Python 3.11 zip from python.org (cached in build\runtime\cache\),
# verifies it, unpacks it, and edits python311._pth so `python.exe -m engine` finds the engine folder that sits
# next to python\ in the installed app's resources\ (embeddable Python ignores the current directory by default).
#
# Integrity: python.org publishes an MD5 for each file on the release page
# (https://www.python.org/downloads/release/python-3119/), not a SHA-256. This script checks that published MD5 and
# also pins a SHA-256 that was computed from the file after the MD5 matched. Both must match.
# The engine uses only the standard library, so nothing else is installed.
$ErrorActionPreference = "Stop"
$root    = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$rt      = Join-Path $root "build\runtime"
$cache   = Join-Path $rt "cache"
$py      = Join-Path $rt "python"
$version = "3.11.9"
$name    = "python-$version-embed-amd64.zip"
$url     = "https://www.python.org/ftp/python/$version/$name"
$md5     = "6d9aa08531d48fcc261ba667e2df17c4"   # published on python.org for this exact file
$sha256  = "009d6bf7e3b2ddca3d784fa09f90fe54336d5b60f0e0f305c37f400bf83cfd3b"

New-Item -ItemType Directory -Force $cache | Out-Null
$zip = Join-Path $cache $name

function Test-Zip($path) {
  if (-not (Test-Path $path)) { return $false }
  $m = (Get-FileHash $path -Algorithm MD5).Hash.ToLower()
  $s = (Get-FileHash $path -Algorithm SHA256).Hash.ToLower()
  return ($m -eq $md5 -and $s -eq $sha256)
}

if (-not (Test-Zip $zip)) {
  Write-Host "Downloading $url"
  Invoke-WebRequest -Uri $url -OutFile $zip -UseBasicParsing
  if (-not (Test-Zip $zip)) { Remove-Item $zip -Force; throw "Checksum mismatch for $name (expected MD5 $md5, SHA-256 $sha256). Download deleted." }
}
Write-Host "Checksums OK: $name"

if (Test-Path $py) { Remove-Item -Recurse -Force $py }
Expand-Archive -Path $zip -DestinationPath $py -Force

# `..` is relative to python\, i.e. resources\, which holds the engine\ package. No `import site`: stdlib only.
$pth = Join-Path $py "python311._pth"
Set-Content -Path $pth -Value @("python311.zip", ".", "..") -Encoding ascii

# Prove it: with resources\ as the working directory, `python -m engine` must resolve.
$probe = Join-Path $rt "probe"
if (Test-Path $probe) { Remove-Item -Recurse -Force $probe }
New-Item -ItemType Directory -Force (Join-Path $probe "res\engine") | Out-Null
Copy-Item -Recurse $py (Join-Path $probe "res\python")
Set-Content (Join-Path $probe "res\engine\__main__.py") "print('runtime-ok')" -Encoding ascii
Set-Content (Join-Path $probe "res\engine\__init__.py") "" -Encoding ascii
Push-Location (Join-Path $probe "res")
try { $out = & ".\python\python.exe" -m engine } finally { Pop-Location }
Remove-Item -Recurse -Force $probe
if ("$out".Trim() -ne "runtime-ok") { throw "Runtime probe failed: $out" }
Write-Host "Runtime ready: $py (python -m engine resolves from resources\)"
