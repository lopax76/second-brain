# 03/11/2026 - Aggiunge a Codex l'hook Stop di Second Brain che libera i file della sessione appena finisce
# (gli esecutori Codex lasciavano i file bloccati 30 minuti). Copia di sicurezza datata prima di scrivere.
#   -Prova : mostra soltanto cosa scriverebbe
# Dopo: in Codex aprire /hooks e approvare l'hook nuovo (un hook non approvato viene saltato in silenzio).
param([switch]$Prova)
$file = Join-Path $env:USERPROFILE '.codex\hooks.json'
$comando = (Join-Path $env:USERPROFILE '.local\bin\second-brain.exe') + ' hook-fine --agente codex'   # senza virgolette: Codex su Windows lo lancia in PowerShell
$d = Get-Content -LiteralPath $file -Raw -Encoding UTF8 | ConvertFrom-Json
$gia = @($d.hooks.Stop | ForEach-Object { $_.hooks } | Where-Object { $_.command -like '*second-brain*hook-fine*' })
if ($gia.Count) { 'Hook già presente: niente da fare.'; return }
$nuovo = [pscustomobject]@{ hooks = @([pscustomobject]@{ type = 'command'; command = $comando; commandWindows = $comando; timeout = 15; statusMessage = 'Second Brain: libera i file' }) }
$d.hooks.Stop = @($d.hooks.Stop) + $nuovo
$json = $d | ConvertTo-Json -Depth 20
if ($Prova) { 'Stop diventerebbe:'; ($d.hooks.Stop | ConvertTo-Json -Depth 20); return }
Copy-Item -LiteralPath $file -Destination ($file + '.bak-20261103-hook-fine')
[IO.File]::WriteAllText($file, $json, (New-Object Text.UTF8Encoding $false))
'Aggiunto. Copia di sicurezza: ' + $file + '.bak-20261103-hook-fine'
'Ora in Codex: /hooks e approva «Second Brain: libera i file».'
