# Surveille les notifications Windows et envoie un signal a room-lights.
#   WhatsApp -> "message" (tres legere lueur bleue)
#
# Lance par room-lights-notify.vbs au demarrage de session. Pour tester :
#   powershell -NoProfile -ExecutionPolicy Bypass -File watch-notifications.ps1 -Once

param(
    [switch]$Once,
    [string]$Match = "WhatsApp",
    [string]$Event = "message",
    [string]$Url = "http://127.0.0.1:8799/event"
)

# une seule instance a la fois, sinon un message allume deux fois
$mutex = New-Object System.Threading.Mutex($false, "Global\room-lights-notify")
if (-not $Once) {
    if (-not $mutex.WaitOne(0)) { exit 0 }
}

Add-Type -AssemblyName System.Runtime.WindowsRuntime
[Windows.UI.Notifications.Management.UserNotificationListener, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
[Windows.UI.Notifications.NotificationKinds, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null

$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]

function Await($WinRtTask, $ResultType) {
    $asTask = $asTaskGeneric.MakeGenericMethod($ResultType)
    $netTask = $asTask.Invoke($null, @($WinRtTask))
    $netTask.Wait(20000) | Out-Null
    $netTask.Result
}

$listener = [Windows.UI.Notifications.Management.UserNotificationListener]::Current
$status = Await $listener.RequestAccessAsync() ([Windows.UI.Notifications.Management.UserNotificationListenerAccessStatus])
if ("$status" -ne "Allowed") {
    "[$(Get-Date -Format 'HH:mm:ss')] acces refuse : $status"
    exit 1
}

function Get-Toasts {
    Await ($listener.GetNotificationsAsync([Windows.UI.Notifications.NotificationKinds]::Toast)) ([System.Collections.Generic.IReadOnlyList[Windows.UI.Notifications.UserNotification]])
}

# au demarrage, on marque l'existant comme deja vu
$seen = @{}
foreach ($n in Get-Toasts) { $seen["$($n.Id)"] = $true }

if ($Once) {
    "[$(Get-Date -Format 'HH:mm:ss')] $($seen.Count) notification(s) deja presentes"
    foreach ($n in Get-Toasts) { "  id=$($n.Id) app=$($n.AppInfo.DisplayInfo.DisplayName)" }
    exit 0
}

"[$(Get-Date -Format 'HH:mm:ss')] surveillance demarree (motif: $Match -> $Event)"

while ($true) {
    try {
        foreach ($n in Get-Toasts) {
            $id = "$($n.Id)"
            if ($seen.ContainsKey($id)) { continue }
            $seen[$id] = $true

            $app = $n.AppInfo.DisplayInfo.DisplayName
            $aumid = $n.AppInfo.AppUserModelId
            $texts = @()
            foreach ($b in $n.Notification.Visual.Bindings) {
                foreach ($t in $b.GetTextElements()) { $texts += $t.Text }
            }
            $haystack = "$app $aumid $($texts -join ' ')"
            $preview = ("$app | " + ($texts -join ' / '))
            if ($preview.Length -gt 110) { $preview = $preview.Substring(0, 110) }
            "[$(Get-Date -Format 'HH:mm:ss')] notif: $preview"

            if ($haystack -match $Match) {
                "[$(Get-Date -Format 'HH:mm:ss')] $app -> $Event"
                try {
                    Invoke-RestMethod -Method Post -Uri $Url -ContentType 'application/json' `
                        -Body (@{ event = $Event; source = $app } | ConvertTo-Json -Compress) -TimeoutSec 3 | Out-Null
                } catch {
                    "[$(Get-Date -Format 'HH:mm:ss')] envoi impossible : $($_.Exception.Message)"
                }
            }
        }
        if ($seen.Count -gt 400) {
            $seen = @{}
            foreach ($n in Get-Toasts) { $seen["$($n.Id)"] = $true }
        }
    } catch {
        "[$(Get-Date -Format 'HH:mm:ss')] erreur : $($_.Exception.Message)"
    }
    Start-Sleep -Seconds 2
}
