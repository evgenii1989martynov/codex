param([switch] $RetryMissing)

$ErrorActionPreference = 'Stop'
$culture = [Globalization.CultureInfo]::InvariantCulture
$zone = [TimeZoneInfo]::FindSystemTimeZoneById('Europe/Moscow')
$day = [TimeZoneInfo]::ConvertTimeFromUtc([datetime]::UtcNow, $zone).ToString('yyyy-MM-dd', $culture)
$history = Join-Path $PSScriptRoot 'dimension-history'
$null = [IO.Directory]::CreateDirectory($history)
$today = Join-Path $history "$day.json"
$lock = [IO.File]::Open((Join-Path $history 'report.lock'), 'OpenOrCreate', 'ReadWrite', 'None')

function Get-Key($name) {
    $key = [Environment]::GetEnvironmentVariable($name)
    if (!$key) { throw 'Missing marketplace API credential' }
    $key
}

function Get-Page($uri, $headers, $body) {
    try {
        Invoke-RestMethod -Uri $uri -Method Post -Headers $headers -ContentType 'application/json' `
            -Body ($body | ConvertTo-Json -Depth 8 -Compress) -MaximumRedirection 0 -TimeoutSec 20
    } catch {
        if ($_.Exception.Response) { throw ('HTTP ' + [int]$_.Exception.Response.StatusCode) }
        throw 'Network request failed'
    }
}

function Get-Cards($account) {
    $key = Get-Key $account.Key
    $cards = [Collections.Generic.List[object]]::new()
    $seen = [Collections.Generic.HashSet[string]]::new()
    $cursors = [Collections.Generic.HashSet[string]]::new()
    $cursor = @{ limit = 100 }
    $lastId = ''
    do {
        if ($account.Platform -eq 'WB') {
            $page = Get-Page 'https://content-api.wildberries.ru/content/v2/get/cards/list' `
                @{ Authorization = $key } @{ settings = @{ cursor = $cursor; filter = @{ withPhoto = -1 } } }
            if ($null -eq $page.cards -or !$page.cursor) { throw 'Unexpected WB response' }
            $batch = @($page.cards)
            $more = $batch.Count -eq 100
            if ($more) {
                if (!$page.cursor.updatedAt -or !$page.cursor.nmID) { throw 'Missing WB cursor' }
                $cursor = @{ limit = 100; updatedAt = $page.cursor.updatedAt; nmID = $page.cursor.nmID }
                $cursorValue = "$($cursor.updatedAt):$($cursor.nmID)"
            }
        } else {
            $page = Get-Page 'https://api-seller.ozon.ru/v4/product/info/attributes' `
                @{ 'Client-Id' = $account.Client; 'Api-Key' = $key } `
                @{ filter = @{ visibility = 'ALL' }; limit = 100; last_id = $lastId }
            if ($null -eq $page.result) { throw 'Unexpected Ozon response' }
            $batch = @($page.result)
            $lastId = [string]$page.last_id
            if ($null -eq $page.total) { throw 'Missing Ozon item count' }
            $more = ($cards.Count + $batch.Count) -lt [int]$page.total
            if ($more -and !$batch.Count) { throw 'Incomplete Ozon result' }
            if ($more -and !$lastId) { throw 'Missing Ozon cursor' }
            $cursorValue = $lastId
        }
        foreach ($card in $batch) {
            if ($account.Platform -eq 'WB') {
                $id = [string]$card.nmID
                $sku = $card.vendorCode
                $raw = @($card.dimensions.length, $card.dimensions.width, $card.dimensions.height)
                $factor = 10
            } else {
                $id = [string]$card.id
                $sku = $card.offer_id
                $raw = @($card.depth, $card.width, $card.height)
                $factor = switch ($card.dimension_unit) { 'mm' { 1 } 'cm' { 10 } 'm' { 1000 } default { 0 } }
            }
            if (!$id -or !$seen.Add($id)) { throw 'Missing or duplicate product ID' }
            $dims = $null
            if ($factor -and @($raw | Where-Object { $null -ne $_ -and $_ -gt 0 }).Count -eq 3) {
                $dims = ($raw | ForEach-Object { ([decimal]$_ * $factor).ToString('0.###', $culture) }) -join ' x '
            }
            $cards.Add([pscustomobject]@{ Id = $id; Sku = ($sku -replace '[\r\n]+', ' '); Dimensions = $dims })
        }
        if ($more -and !$cursors.Add($cursorValue)) { throw 'Repeated page cursor' }
        if ($more -and $account.Platform -eq 'WB') { Start-Sleep -Milliseconds 650 }
    } while ($more)
    if (!$cards.Count) { throw 'No cards returned' }
    return $cards.ToArray()
}

try {
    if ((Test-Path -LiteralPath $today) -and !$RetryMissing) {
        Write-Output "Dimension report already sent for $day"
        return
    }
    $current = if (Test-Path -LiteralPath $today) {
        Get-Content -Raw -Encoding utf8 -LiteralPath $today | ConvertFrom-Json
    }
    $oldFile = Get-ChildItem -LiteralPath $history -File -Filter '????-??-??.json' |
        Where-Object { $_.BaseName -lt $day } |
        Sort-Object Name -Descending | Select-Object -First 1
    $old = if ($oldFile) { Get-Content -Raw -Encoding utf8 -LiteralPath $oldFile.FullName | ConvertFrom-Json }
    $accounts = @(
        @{ Id='WB_STARTSEVA_TOKEN'; Platform='WB'; Label='WB Старцева'; Key='WB_STARTSEVA_TOKEN' },
        @{ Id='WB_MARTYNOV_TOKEN'; Platform='WB'; Label='WB Мартынов'; Key='WB_MARTYNOV_TOKEN' },
        @{ Id='oz-startseva'; Platform='Ozon'; Label='Ozon Старцева'; Key='OZON_STARTSEVA_TOKEN'; Client=$env:OZON_STARTSEVA_CLIENT_ID },
        @{ Id='oz-martynov'; Platform='Ozon'; Label='Ozon Мартынов'; Key='OZON_MARTYNOV_TOKEN'; Client=$env:OZON_MARTYNOV_CLIENT_ID }
    )
    $lines = [Collections.Generic.List[string]]::new()
    $lines.Add("Габариты упаковки • $day")
    $lines.Add('Длина x ширина x высота, мм')
    $state = [ordered]@{}
    foreach ($account in $accounts) {
        $saved = if ($current) { $current.($account.Id) }
        if ($saved -and $saved.Date -eq $day) {
            $state[$account.Id] = $saved
            continue
        }
        $previous = if ($saved) { $saved } elseif ($old) { $old.($account.Id) }
        try {
            $cards = @(Get-Cards $account)
        } catch {
            $lines.Add("$($account.Label): не удалось проверить ($($_.Exception.Message)).")
            if ($previous) { $state[$account.Id] = $previous }
            continue
        }
        $state[$account.Id] = @{ Date = $day; Cards = $cards }
        $missing = @($cards | Where-Object { !$_.Dimensions }).Count
        if (!$previous) {
            $lines.Add("$($account.Label): первый снимок, $($cards.Count) карточек. Сравнение со следующей проверки.")
        } else {
            $byId = @{}
            foreach ($card in $previous.Cards) { $byId[$card.Id] = $card }
            $changes = [Collections.Generic.List[string]]::new()
            $added = 0
            foreach ($card in $cards) {
                $before = $byId[$card.Id]
                if (!$before) { $added++; continue }
                $byId.Remove($card.Id)
                if ($before.Dimensions -ne $card.Dimensions) {
                    $from = if ($before.Dimensions) { $before.Dimensions } else { 'нет данных' }
                    $to = if ($card.Dimensions) { $card.Dimensions } else { 'нет данных' }
                    $changes.Add("$($card.Sku) [$($card.Id)]: $from -> $to")
                }
            }
            if ($changes.Count) {
                $lines.Add("$($account.Label): изменено $($changes.Count), снимок для сравнения $($previous.Date).")
                $lines.AddRange($changes)
            } else {
                $lines.Add("$($account.Label): изменений нет ($($cards.Count) карточек, сравнение с $($previous.Date)).")
            }
            if ($added -or $byId.Count) { $lines.Add("В выгрузке новых: $added; выбыло: $($byId.Count).") }
        }
        if ($missing) { $lines.Add("Без полных габаритов: $missing.") }
        $lines.Add('')
    }

    $parts = [Collections.Generic.List[string]]::new()
    $reportPath = [IO.Path]::GetTempFileName()
    try {
        $chunk = ''
        foreach ($line in $lines) {
            if ($chunk.Length + $line.Length -gt 3800) {
                [IO.File]::WriteAllText($reportPath, $chunk, [Text.Encoding]::UTF8)
                & (Join-Path $PSScriptRoot 'send-telegram-sales-report.ps1') -ReportPath $reportPath
                $parts.Add([IO.File]::ReadAllText($reportPath))
                $chunk = ''
            }
            $chunk += "$line`n"
        }
        if ($chunk.Trim()) {
            [IO.File]::WriteAllText($reportPath, $chunk.Trim(), [Text.Encoding]::UTF8)
            & (Join-Path $PSScriptRoot 'send-telegram-sales-report.ps1') -ReportPath $reportPath
            $parts.Add([IO.File]::ReadAllText($reportPath))
        }
        if ($env:DIMENSION_GROUP_COPY) {
            [IO.File]::WriteAllText($env:DIMENSION_GROUP_COPY, (ConvertTo-Json -InputObject $parts.ToArray() -Compress))
        }
        $draft = "$today.tmp"
        [IO.File]::WriteAllText($draft, ($state | ConvertTo-Json -Depth 8), [Text.Encoding]::UTF8)
        if ($current) { [IO.File]::Replace($draft, $today, "$today.bak") }
        else { [IO.File]::Move($draft, $today) }
        Write-Output "Dimension report sent."
    } finally { [IO.File]::Delete($reportPath) }
} finally { $lock.Dispose() }
