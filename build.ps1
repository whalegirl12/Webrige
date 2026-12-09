param(
    [Parameter(Mandatory = $true)] [string] $Output,
    [Parameter(Mandatory = $true)] [string] $InnoCompiler,
    [string] $TransportRoot = 'E:\WhaleGirl',
    [string] $PythonRuntime = 'E:\WhaleGirl\runtime\python',
    [string] $NodeRuntime = 'E:\WhaleGirl\runtime\node.exe',
    [string] $StageDirectory = 'stage',
    [string] $VoiceOutput = '',
    [string] $VoiceDotnet = 'dotnet',
    [switch] $SourceOnly,
    [switch] $StageOnly
)
$ErrorActionPreference = 'Stop'
$sourceRoot = $PSScriptRoot
$stageRoot = Join-Path $sourceRoot $StageDirectory
$outputRoot = [IO.Path]::GetFullPath($Output)
$utf8 = [Text.UTF8Encoding]::new($false)
$null = New-Item -ItemType Directory -Force -Path $stageRoot, $outputRoot, (Join-Path $stageRoot 'licenses')

if (-not (Test-Path -LiteralPath (Join-Path $sourceRoot 'transport-source'))) {
    $sourceTransport = Join-Path $sourceRoot 'transport-source'
    $null = New-Item -ItemType Directory -Force -Path (Join-Path $sourceTransport 'bridge'), (Join-Path $sourceTransport 'examples')
    Get-ChildItem -LiteralPath (Join-Path $TransportRoot 'bridge') -File | Where-Object Extension -eq '.py' | Copy-Item -Destination (Join-Path $sourceTransport 'bridge')
    Copy-Item -LiteralPath (Join-Path $TransportRoot 'bridge\requirements.txt') -Destination (Join-Path $sourceTransport 'bridge')
    foreach ($name in @('uia_compat.py','media_fallback.py')) {
        Copy-Item -LiteralPath (Join-Path $TransportRoot "examples\$name") -Destination (Join-Path $sourceTransport 'examples')
    }
    Copy-Item -LiteralPath (Join-Path $TransportRoot 'LICENSE') -Destination (Join-Path $sourceRoot 'LICENSE')
    Copy-Item -LiteralPath (Join-Path $TransportRoot 'NOTICE.md') -Destination (Join-Path $sourceTransport 'UPSTREAM-NOTICE.md')
    $senderPath = Join-Path $sourceTransport 'bridge\sender_mixin.py'
    $senderSource = [IO.File]::ReadAllText($senderPath).Replace("`r`n", "`n")
    $marker = "            if not operation.can_continue():`n                return operation.result.handled`n            if uia_available:"
    if ([regex]::Matches($senderSource, [regex]::Escape($marker)).Count -ne 1) { throw 'Could not locate the UIA dispatch boundary.' }
    $newMarker = "            if not operation.can_continue():`n                return operation.result.handled`n            if getattr(G, 'WEBRIGE_UIA_ONLY', False):`n                return False`n            if uia_available:"
    [IO.File]::WriteAllText($senderPath, $senderSource.Replace($marker, $newMarker), $utf8)
}

if ($SourceOnly) { return }

$compiler = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
$python = Join-Path $PythonRuntime 'python.exe'
Push-Location -LiteralPath $sourceRoot
try {
    & $python -B 'icon.py'
    if ($LASTEXITCODE -ne 0) { throw 'Could not build the app icon.' }
    $program = Join-Path $stageRoot 'Webrige.exe'
    $cscRoot = Split-Path $compiler -Parent
    $refs = @('WPF\PresentationCore.dll','WPF\PresentationFramework.dll','WPF\WindowsBase.dll','System.Xaml.dll') |
        ForEach-Object { '/reference:' + (Join-Path $cscRoot $_) }
    & $compiler /nologo /target:winexe /platform:x64 /optimize+ /codepage:65001 /reference:System.Windows.Forms.dll /reference:System.Web.Extensions.dll /reference:System.Security.dll /reference:System.IO.Compression.dll /reference:System.IO.Compression.FileSystem.dll @refs /win32icon:Webrige.ico "/out:$program" Webrige.cs Webrige.Settings.cs Webrige.Diagnostics.cs Webrige.Release.cs Webrige.Appearance.cs
    if ($LASTEXITCODE -ne 0) { throw 'Could not compile Webrige.exe.' }
    $bridgeSource = Join-Path $sourceRoot 'transport-source'
    foreach ($folder in @('bridge','examples')) {
        $targetFolder = Join-Path $stageRoot $folder
        $null = New-Item -ItemType Directory -Force -Path $targetFolder
        Get-ChildItem -LiteralPath (Join-Path $bridgeSource $folder) -File | Copy-Item -Destination $targetFolder
    }
    foreach ($filename in @('webrige.py','bridge_entry.py','acp_client.py','codex_client.py','conversation.py','media_features.py','harness_permissions.mjs',
        'engines.py','desktop_client.py','attachments.py','wechat_tools.py','wechat_accounts.py','diagnostics.py','persona_engine.py','document_ops.py','image_ocr.py','reply_format.py','Theme.xaml','Webrige.ico')) {
        Copy-Item -LiteralPath $filename -Destination $stageRoot
    }
    $personaStage = Join-Path $stageRoot 'persona-runtime'
    $null = New-Item -ItemType Directory -Force -Path $personaStage
    & robocopy (Join-Path $sourceRoot 'persona-runtime') $personaStage /E /R:1 /W:1 /NFL /NDL /NJH /NJS /NP
    if ($LASTEXITCODE -ge 8) { throw 'Could not stage the persona modules.' }
    if ((& $NodeRuntime -p 'process.version') -ne 'v24.22.3') { throw 'The Node.js binary must match the bundled license and version.' }
    Copy-Item -LiteralPath $NodeRuntime -Destination (Join-Path $personaStage 'node.exe')
    $guide = Get-ChildItem -LiteralPath $sourceRoot -Filter '*.txt' -File | Where-Object { $_.Name -notmatch '^(NOTICE|NAudio-LICENSE)\.txt$' } | Select-Object -First 1
    Copy-Item -LiteralPath $guide.FullName -Destination $stageRoot
    $licenseRoot = Join-Path $stageRoot 'licenses'
    Copy-Item -LiteralPath 'LICENSE','NOTICE.txt','NAudio-LICENSE.txt',(Join-Path $bridgeSource 'UPSTREAM-NOTICE.md') -Destination $licenseRoot
    $targetRuntime = Join-Path $stageRoot 'python'
    $null = New-Item -ItemType Directory -Force -Path $targetRuntime
    & robocopy $PythonRuntime $targetRuntime /E /R:1 /W:1 /NFL /NDL /NJH /NJS /NP /XD '__pycache__' 'wechatauto' 'wechatauto_replica-1.2.9.dist-info' 'wechatauto_replica-1.2.10.dist-info' /XF '*.pyc' 'python.cat'
    if ($LASTEXITCODE -ge 8) { throw 'Could not stage the Python runtime.' }
    $site = Join-Path $targetRuntime 'Lib\site-packages'
    $vendor = Join-Path $sourceRoot 'vendor'
    $pdfPackage = Join-Path $vendor 'pypdf-7.2.0-py3-none-any.whl'
    if ((Get-FileHash -LiteralPath $pdfPackage).Hash -ine '5edb9b033dd55cecead9303370e6854c1a3b979669bde1c46024cde0228405b1') {
        throw 'The pypdf wheel checksum did not match.'
    }
    $libraries = Join-Path $stageRoot 'libraries'
    $null = New-Item -ItemType Directory -Force -Path $libraries
    Copy-Item -LiteralPath $pdfPackage -Destination $libraries
    foreach ($entry in Get-Content -LiteralPath (Join-Path $vendor 'MANIFEST.sha256')) {
        if ($entry -notmatch '^([a-f0-9]{64})  (wechatauto/.+)$') { throw 'Invalid WeChat Auto vendor manifest.' }
        $sha = $Matches[1]
        $relative = $Matches[2]
        $from = Join-Path $vendor $relative
        if ((Get-FileHash -LiteralPath $from).Hash -ine $sha) { throw "WeChat Auto vendor hash mismatch: $relative" }
        if ($relative.StartsWith('wechatauto/dist-info/')) {
            $relative = $relative.Replace('wechatauto/dist-info/', 'wechatauto_replica-1.3.0.2.dist-info/')
        }
        $destination = Join-Path $site $relative
        $null = New-Item -ItemType Directory -Force -Path (Split-Path -Parent $destination)
        Copy-Item -LiteralPath $from -Destination $destination
    }
    & (Join-Path $targetRuntime 'python.exe') -B -c "import wechatauto; assert wechatauto.__version__ == '1.3.0.2'"
    if ($LASTEXITCODE -ne 0) { throw 'WeChat Auto runtime did not load the expected version.' }
    $voiceStage = Join-Path $stageRoot 'voice'
    if (-not $VoiceOutput) {
        & $VoiceDotnet publish 'voice-worker\WebrigeVoice.csproj' -c Release --self-contained -o $voiceStage
        if ($LASTEXITCODE -ne 0) { throw 'Could not publish WebrigeVoice.' }
    } else {
        & robocopy $VoiceOutput $voiceStage /E /R:1 /W:1 /NFL /NDL /NJH /NJS /NP /XF '*.pdb'
        if ($LASTEXITCODE -ge 8) { throw 'Could not stage WebrigeVoice.' }
    }
    if (-not (Test-Path -LiteralPath (Join-Path $voiceStage 'WebrigeVoice.exe'))) { throw 'Missing Webrige voice worker.' }
    if ($StageOnly) {
        $global:LASTEXITCODE = 0
        return
    }
    & $InnoCompiler /Q "/O$outputRoot" "/DStageRoot=$StageDirectory" 'installer.iss'
    if ($LASTEXITCODE -ne 0) { throw 'Could not build the installer.' }
} finally {
    Pop-Location
}
