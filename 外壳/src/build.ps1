$ErrorActionPreference = 'Stop'
function Get-Sha256([string]$path) {
    $stream = [IO.File]::OpenRead($path)
    $hash = [Security.Cryptography.SHA256]::Create()
    try { return [BitConverter]::ToString($hash.ComputeHash($stream)).Replace('-','') }
    finally { $hash.Dispose(); $stream.Dispose() }
}
$root = Split-Path -Parent $PSScriptRoot
$version = '1.0.3537.50'
$sha256 = '5EA526BBD728ADDA0DA4D31219267E96460494A427E4894C4E09D9F320F4B9AA'
$packages = Join-Path $root 'packages'
$out = Join-Path $root 'out\AssistBar'
$null = New-Item -ItemType Directory -Path $packages,$out -Force
$file = Join-Path $packages "Microsoft.Web.WebView2.$version.nupkg"
if (!(Test-Path -LiteralPath $file)) {
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    $url = "https://api.nuget.org/v3-flatcontainer/microsoft.web.webview2/$version/microsoft.web.webview2.$version.nupkg"
    $download = "$file.$PID.tmp"
    try {
        Invoke-WebRequest -UseBasicParsing -Uri $url -OutFile $download
        if ((Get-Sha256 $download) -ne $sha256) { throw 'Unexpected NuGet package SHA256.' }
        Move-Item -LiteralPath $download -Destination $file
    } finally { if (Test-Path -LiteralPath $download) { Remove-Item -LiteralPath $download } }
}
if ((Get-Sha256 $file) -ne $sha256) { throw "Invalid SHA256: $file" }
$csc = Join-Path $env:SystemRoot 'Microsoft.NET\Framework\v4.0.30319\csc.exe'
if (!(Test-Path -LiteralPath $csc)) { throw 'Missing .NET Framework C# compiler.' }
Add-Type -AssemblyName System.IO.Compression.FileSystem
$zip = [IO.Compression.ZipFile]::OpenRead($file)
try {
    foreach ($entry in @('lib/net462/Microsoft.Web.WebView2.Core.dll','build/native/x86/WebView2Loader.dll','LICENSE.txt','NOTICE.txt')) {
        $dest = Join-Path $out ([IO.Path]::GetFileName($entry))
        [IO.Compression.ZipFileExtensions]::ExtractToFile($zip.GetEntry($entry),$dest,$true)
    }
} finally { $zip.Dispose() }
$exe = Join-Path $out 'AssistBar.exe'
$sources = Get-ChildItem -Path (Join-Path $PSScriptRoot '*.cs') | ForEach-Object FullName
& $csc /nologo /target:winexe /platform:x86 /optimize+ /utf8output /codepage:65001 /warnaserror+ "/out:$exe" "/win32manifest:$PSScriptRoot\app.manifest" "/win32icon:$PSScriptRoot\AssistBar.ico" "/reference:$out\Microsoft.Web.WebView2.Core.dll" /reference:System.Windows.Forms.dll /reference:System.Drawing.dll /reference:System.Web.Extensions.dll $sources
if ($LASTEXITCODE -ne 0) { throw 'C# compilation failed.' }
$config = Join-Path $out 'assistbar.json'
if (!(Test-Path -LiteralPath $config)) { Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'assistbar.json') -Destination $config }
Write-Host "Built $exe"
