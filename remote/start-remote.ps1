# Maintient le tunnel HTTPS sortant vers l'API distante room-lights et publie
# l'adresse courante du tunnel dans un gist public (l'URL n'est pas un secret :
# l'API exige le jeton de remote.local.json).
# Lance au demarrage de Windows par room-lights-remote.vbs, sans fenetre.
$ErrorActionPreference = "SilentlyContinue"
$mutex = New-Object System.Threading.Mutex($false, "Local\RoomLightsRemoteTunnel")
if (-not $mutex.WaitOne(0)) { exit 0 }

$repo = Split-Path -Parent $PSScriptRoot
if (-not (Test-Path (Join-Path $repo "remote.local.json"))) { exit 0 }

$gistId = "2a9eba1146972ab1d11b61fbc408d137"
$apiPort = 8800
$dataDir = Join-Path $env:LOCALAPPDATA "room-lights"
New-Item -ItemType Directory -Force -Path $dataDir | Out-Null
$outLog = Join-Path $dataDir "tunnel-out.log"
$errLog = Join-Path $dataDir "tunnel-err.log"
$urlFile = Join-Path $dataDir "tunnel-url.txt"
$pubLog = Join-Path $dataDir "publish.log"

$cf = Join-Path $dataDir "cloudflared.exe"
if (-not (Test-Path $cf)) {
    $existing = Join-Path $env:APPDATA "WhisperFlow\alexa\cloudflared.exe"
    if (Test-Path $existing) {
        Copy-Item $existing $cf -Force
    } else {
        try {
            Invoke-WebRequest -UseBasicParsing -Uri "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe" -OutFile $cf
        } catch {}
    }
}
if (-not (Test-Path $cf)) { exit 0 }

$gh = "C:\Program Files\GitHub CLI\gh.exe"
if (-not (Test-Path $gh)) {
    $cmd = Get-Command gh.exe -ErrorAction SilentlyContinue
    if ($cmd) { $gh = $cmd.Source }
}

function Test-LocalApi {
    try {
        $client = New-Object System.Net.Sockets.TcpClient
        $task = $client.ConnectAsync("127.0.0.1", $apiPort)
        $ok = $task.Wait(350) -and $client.Connected
        $client.Close()
        return $ok
    } catch { return $false }
}

function Publish-Pointer([string]$url) {
    if (-not (Test-Path $gh)) {
        Add-Content $pubLog "$(Get-Date -Format o) gh introuvable"
        return $false
    }
    $content = (@{ url = $url; updated = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds() } | ConvertTo-Json -Compress)
    $payload = (@{ files = @{ "room-lights.json" = @{ content = $content } } } | ConvertTo-Json -Depth 5 -Compress)
    $tmp = Join-Path $dataDir "gist-update.json"
    [System.IO.File]::WriteAllText($tmp, $payload, (New-Object System.Text.UTF8Encoding($false)))
    try {
        $env:GH_PROMPT_DISABLED = "1"
        $out = (& $gh api --method PATCH "/gists/$gistId" --input $tmp 2>&1 | Out-String)
        $code = $LASTEXITCODE
        $line = ($out -replace "\s+", " ").Trim()
        if ($line.Length -gt 160) { $line = $line.Substring(0, 160) }
        Add-Content $pubLog "$(Get-Date -Format o) code=$code $line"
        return ($code -eq 0)
    } catch {
        Add-Content $pubLog "$(Get-Date -Format o) exception $($_.Exception.Message)"
        return $false
    }
}

while ($true) {
    if (-not (Test-LocalApi)) { Start-Sleep -Seconds 3; continue }

    Remove-Item $outLog, $errLog -Force -ErrorAction SilentlyContinue
    $proc = Start-Process -FilePath $cf -ArgumentList @("tunnel", "--url", "http://127.0.0.1:$apiPort", "--no-autoupdate", "--protocol", "http2") `
        -WindowStyle Hidden -RedirectStandardOutput $outLog -RedirectStandardError $errLog -PassThru

    $public = $null
    for ($i = 0; $i -lt 90; $i++) {
        $text = ""
        try { $text += (Get-Content $outLog -Raw -ErrorAction SilentlyContinue) } catch {}
        try { $text += (Get-Content $errLog -Raw -ErrorAction SilentlyContinue) } catch {}
        $m = [regex]::Match([string]$text, "https://[a-zA-Z0-9-]+\.trycloudflare\.com")
        if ($m.Success) { $public = $m.Value; break }
        if ($proc.HasExited) { break }
        Start-Sleep -Milliseconds 500
    }

    $published = $false
    $nextPublish = Get-Date
    if ($public) {
        try { [System.IO.File]::WriteAllText($urlFile, $public, [System.Text.Encoding]::ASCII) } catch {}
    }
    while (-not $proc.HasExited) {
        if ($public -and -not $published -and (Get-Date) -ge $nextPublish) {
            if (Publish-Pointer $public) { $published = $true } else { $nextPublish = (Get-Date).AddSeconds(30) }
        }
        Start-Sleep -Seconds 2
    }
    Start-Sleep -Seconds 3
}
