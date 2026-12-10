param([Parameter(Mandatory)][ValidateSet('restore', 'save')][string] $Mode)

$ErrorActionPreference = 'Stop'
$directory = Join-Path $PSScriptRoot 'dimension-history'
$encrypted = Join-Path $PSScriptRoot 'dimension-state.bin'
$key = [Convert]::FromBase64String($env:DIMENSION_STATE_KEY)
if ($key.Length -ne 32) { throw 'DIMENSION_STATE_KEY must encode 32 random bytes' }
$cipher = [Security.Cryptography.AesGcm]::new($key, 16)
try {
    if ($Mode -eq 'restore') {
        if (!(Test-Path -LiteralPath $encrypted)) { return }
        $bytes = [IO.File]::ReadAllBytes($encrypted)
        if ($bytes.Length -lt 29) { throw 'Invalid encrypted snapshot' }
        $plain = [byte[]]::new($bytes.Length - 28)
        $cipher.Decrypt([byte[]]$bytes[0..11], [byte[]]$bytes[28..($bytes.Length - 1)], [byte[]]$bytes[12..27], $plain)
        $snapshot = [Text.Encoding]::UTF8.GetString($plain) | ConvertFrom-Json
        $day = [datetime]::ParseExact($snapshot.day, 'yyyy-MM-dd', [Globalization.CultureInfo]::InvariantCulture)
        $null = [IO.Directory]::CreateDirectory($directory)
        $snapshot.state | ConvertTo-Json -Depth 10 | Set-Content -LiteralPath (Join-Path $directory ($day.ToString('yyyy-MM-dd') + '.json')) -Encoding utf8
        return
    }

    $latest = Get-ChildItem -LiteralPath $directory -File -Filter '????-??-??.json' |
        Sort-Object Name -Descending | Select-Object -First 1
    if (!$latest) { throw 'No dimension snapshot to save' }
    $state = Get-Content -Raw -LiteralPath $latest.FullName | ConvertFrom-Json
    $plain = [Text.Encoding]::UTF8.GetBytes((@{day=$latest.BaseName; state=$state} | ConvertTo-Json -Depth 10 -Compress))
    $nonce = [Security.Cryptography.RandomNumberGenerator]::GetBytes(12)
    $tag = [byte[]]::new(16)
    $ciphertext = [byte[]]::new($plain.Length)
    $cipher.Encrypt($nonce, $plain, $ciphertext, $tag)
    [IO.File]::WriteAllBytes($encrypted, [byte[]]($nonce + $tag + $ciphertext))
} finally {
    $cipher.Dispose()
}
