param([Parameter(Mandatory)][ValidateSet('restore','save')][string] $Mode)

$ErrorActionPreference = 'Stop'
$plaintextPath = Join-Path $PSScriptRoot 'hourly-dimension-state.json'
$encryptedPath = Join-Path $PSScriptRoot 'hourly-dimension-state.bin'
$key = [Convert]::FromBase64String($env:DIMENSION_STATE_KEY)
if ($key.Length -ne 32) { throw 'DIMENSION_STATE_KEY must encode 32 random bytes' }
$cipher = [Security.Cryptography.AesGcm]::new($key, 16)
try {
    if ($Mode -eq 'restore') {
        if (!(Test-Path -LiteralPath $encryptedPath)) { return }
        $bytes = [IO.File]::ReadAllBytes($encryptedPath)
        if ($bytes.Length -lt 29) { throw 'Invalid encrypted hourly state' }
        $plain = [byte[]]::new($bytes.Length - 28)
        $cipher.Decrypt([byte[]]$bytes[0..11], [byte[]]$bytes[28..($bytes.Length - 1)], [byte[]]$bytes[12..27], $plain)
        [IO.File]::WriteAllBytes($plaintextPath,$plain)
        return
    }
    if (!(Test-Path -LiteralPath $plaintextPath)) { return }
    $plain = [IO.File]::ReadAllBytes($plaintextPath)
    $nonce = [Security.Cryptography.RandomNumberGenerator]::GetBytes(12)
    $tag = [byte[]]::new(16)
    $encrypted = [byte[]]::new($plain.Length)
    $cipher.Encrypt($nonce,$plain,$encrypted,$tag)
    [IO.File]::WriteAllBytes($encryptedPath,[byte[]]($nonce + $tag + $encrypted))
} finally {
    $cipher.Dispose()
}
