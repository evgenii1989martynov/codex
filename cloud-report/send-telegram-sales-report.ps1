param([switch]$DiscountsOnly)

$ErrorActionPreference='Stop'
if ($env:GITHUB_EVENT_NAME -ne 'schedule' -or $env:GITHUB_RUN_ATTEMPT -ne '1') {throw 'Scheduled delivery only'}
$files=if($DiscountsOnly){@('СПП WB и соинвест Ozon.pdf')}else{@('Аналитика.xlsx','Потери прибыли.xlsx','Сводка.pdf')}
$destinations=@($env:TELEGRAM_CHAT_ID.Trim(),$env:TELEGRAM_REPORT_GROUP_ID.Trim())
if($destinations[0] -notmatch '^\d+$' -or $destinations[1] -notmatch '^-\d+$'){throw 'Invalid destinations'}
$base='https://api.telegram.org/bot'+$env:TELEGRAM_BOT_TOKEN.Trim()
foreach($id in $destinations){
 try{$chat=Invoke-RestMethod "$base/getChat" -Method Post -Body @{chat_id=$id} -TimeoutSec 20 -MaximumRedirection 0}catch{throw 'Chat check failed'}
 if(!$chat.ok -or [string]$chat.result.id -ne $id -or ($id.StartsWith('-') -and $chat.result.title -notmatch 'Итоги')){throw 'Destination mismatch'}
}
$failed=0
foreach($id in $destinations){
 foreach($name in $files){
  try{
   $file=Get-Item -LiteralPath $name
   $r=Invoke-RestMethod "$base/sendDocument" -Method Post -Form @{chat_id=$id;document=$file;disable_notification='true';disable_content_type_detection='true'} -MaximumRedirection 0 -TimeoutSec 90
   if(!$r.ok -or !$r.result.message_id -or [string]$r.result.chat.id -ne $id -or $r.result.document.file_size -ne $file.Length){throw 'Receipt missing'}
   Write-Output "Confirmed document $name"
  }catch{$failed++;Write-Warning "Unconfirmed document $name"}
  Start-Sleep -Seconds 2
 }
}
if($failed){throw "Unconfirmed deliveries: $failed"}


