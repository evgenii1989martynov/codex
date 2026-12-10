param(
    [Parameter(Mandatory = $true)]
    [string] $ReportPath
)

$ErrorActionPreference = 'Stop'
if (!$env:TELEGRAM_BOT_TOKEN -or !$env:TELEGRAM_CHAT_ID) { throw 'Missing Telegram settings' }
$botToken = $env:TELEGRAM_BOT_TOKEN
$report = [IO.File]::ReadAllText((Resolve-Path -LiteralPath $ReportPath).Path, [Text.Encoding]::UTF8)
$payload = @{ chat_id = $env:TELEGRAM_CHAT_ID; text = $report } | ConvertTo-Json -Compress

try {
    $result = Invoke-RestMethod -Uri ('https://api.telegram.org/bot' + $botToken + '/sendMessage') `
        -Method Post -ContentType 'application/json; charset=utf-8' `
        -Body ([Text.Encoding]::UTF8.GetBytes($payload)) -MaximumRedirection 0 -TimeoutSec 20
} catch {
    if ($_.Exception.Response) {
        throw ('Telegram returned HTTP ' + [int]$_.Exception.Response.StatusCode)
    }
    throw 'Telegram request failed'
}

if (!$result.ok -or !$result.result.message_id) {
    throw 'Telegram did not confirm delivery'
}
Write-Output ('Telegram message sent. Message ID: ' + $result.result.message_id)
