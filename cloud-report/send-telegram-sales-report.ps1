param([switch]$DiscountsOnly)

$ErrorActionPreference = 'Stop'
$scheduled = $env:GITHUB_EVENT_NAME -eq 'schedule'
$manual = $env:GITHUB_EVENT_NAME -eq 'workflow_dispatch' -and $env:REPORT_MANUAL_DELIVERY -eq 'true'
$recovery = $env:GITHUB_EVENT_NAME -eq 'push' -and $env:RECOVER_REPORT_RUN -eq '50730638216' -and
    $env:GITHUB_WORKFLOW -eq 'Recover daily report 50730638216' -and [DateTime]::UtcNow.ToString('yyyy-MM-dd') -eq '2026-12-21' -and !$DiscountsOnly
if ((!$recovery -and !$scheduled -and !$manual) -or $env:GITHUB_RUN_ATTEMPT -ne '1') {
    throw 'Delivery requires a first scheduled attempt or an explicit manual request'
}

$names = if ($DiscountsOnly) {
    @('СПП WB и соинвест Ozon.pdf')
} else {
    @('Аналитика.xlsx','Потери прибыли.xlsx','Сводка.pdf')
}
$documents = foreach ($name in $names) {
    $file = Get-Item -LiteralPath $name
    if ($file.Length -lt 1000) { throw "Invalid document size for $name" }
    if ($file.Extension -eq '.xlsx') {
        $zip = [IO.Compression.ZipFile]::OpenRead($file.FullName)
        try {
            if (!$zip.GetEntry('xl/workbook.xml')) { throw "Invalid workbook $name" }
        } finally { $zip.Dispose() }
        $mime = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    } else {
        $bytes = [IO.File]::ReadAllBytes($file.FullName)
        if ([Text.Encoding]::ASCII.GetString($bytes,0,5) -cne '%PDF-') { throw "Invalid PDF $name" }
        $mime = 'application/pdf'
    }
    @{File=$file; Mime=$mime}
}

$targets = [ordered]@{
    private = ([string]$env:TELEGRAM_CHAT_ID).Trim()
    group = ([string]$env:TELEGRAM_REPORT_GROUP_ID).Trim()
}
$base = 'https://api.telegram.org/bot' + $env:TELEGRAM_BOT_TOKEN.Trim()
function New-TelegramDocumentBody($File, $Mime, $ChatId, $Boundary) {
    $encoding = [Text.Encoding]::UTF8
    $crlf = [string][char]13 + [char]10
    $stream = [IO.MemoryStream]::new()
    try {
        $fields = [ordered]@{chat_id=$ChatId; disable_notification='true'; disable_content_type_detection='true'}
        foreach ($field in $fields.GetEnumerator()) {
            $disposition = 'Content-Disposition: form-data; name="' + $field.Key + '"'
            $stream.Write($encoding.GetBytes("--$Boundary$crlf$disposition$crlf$crlf$($field.Value)$crlf"))
        }
        $disposition = 'Content-Disposition: form-data; name="document"; filename="' + $File.Name + '"'
        $stream.Write($encoding.GetBytes("--$Boundary$crlf$disposition$crlf" + "Content-Type: $Mime$crlf$crlf"))
        $stream.Write([IO.File]::ReadAllBytes($File.FullName))
        $stream.Write($encoding.GetBytes("$crlf--$Boundary--$crlf"))
        return ,$stream.ToArray()
    } finally { $stream.Dispose() }
}

$failed = 0
foreach ($target in $targets.GetEnumerator()) {
    $pattern = if ($target.Key -eq 'private') { '^\d+$' } else { '^-\d+$' }
    $chat = $null
    $reason = 'invalid destination'
    if ($target.Value -match $pattern) {
        for ($attempt = 1; $attempt -le 3; $attempt++) {
            try {
                $chat = Invoke-RestMethod "$base/getChat" -Method Post -Body @{chat_id=$target.Value} -TimeoutSec 20 -MaximumRedirection 0
                $reason = 'chat mismatch'
                break
            } catch {
                $status = [int]$_.Exception.Response.StatusCode
                $reason = "HTTP $status / $($_.Exception.GetType().Name)"
                if ($attempt -eq 3 -or ($status -ge 400 -and $status -lt 500 -and $status -notin 408,429)) { break }
                Start-Sleep -Seconds (5 * $attempt)
            }
        }
    }
    if (!$chat.ok -or [string]$chat.result.id -ne $target.Value -or
        ($target.Key -eq 'group' -and $chat.result.title -notmatch 'Итоги') -or
        ($target.Key -eq 'private' -and $chat.result.type -ne 'private')) {
        $failed += @($documents).Count
        Write-Warning "Skipped $($target.Key) | $reason"
        continue
    }
    foreach ($document in $documents) {
        $file = $document.File
        $mime = $document.Mime
        try {
            $boundary = 'Report' + [Guid]::NewGuid().ToString('N')
            $body = New-TelegramDocumentBody $file $mime $target.Value $boundary
            $receipt = Invoke-RestMethod "$base/sendDocument" -Method Post -Body $body -ContentType "multipart/form-data; boundary=$boundary" -MaximumRedirection 0 -TimeoutSec 90
            $sent = $receipt.result.document
            if (!$receipt.ok -or !$receipt.result.message_id -or [string]$receipt.result.chat.id -ne $target.Value -or
                $receipt.result.caption -or $sent.file_name -cne $file.Name -or $sent.mime_type -ne $mime -or $sent.file_size -ne $file.Length) {
                throw 'Document receipt metadata mismatch'
            }
            Write-Output "Confirmed $($target.Key) | $($sent.file_name) | $($sent.mime_type)"
        } catch {
            $failed++
            Write-Warning "Unconfirmed $($target.Key) | $($file.Name) | $($_.Exception.GetType().Name)"
        }
        Start-Sleep -Seconds 2
    }
}
if ($failed) { throw "Unconfirmed deliveries: $failed" }
