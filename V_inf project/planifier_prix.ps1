# planifier_prix.ps1 : cree UNIQUEMENT la tache SkiPanel_Prix (releve hebdomadaire des forfaits).
# Ne touche pas a SkiPanel_Collecte ni a SkiPanel_Verification.
#
#   - mercredi 10:00 : releve complet (~1 h 10)
#   - mercredi 14:00 : rattrapage. Si le releve du jour est complet, il s'arrete aussitot
#                      sans aucune requete ; sinon il reprend les stations manquantes.
#   collect_prices.py cede toujours la place a collect.py (collect.lock, 07:45-08:30, 16:45-17:30).
#
# Lancer :     powershell -ExecutionPolicy Bypass -File .\planifier_prix.ps1
# Supprimer :  Unregister-ScheduledTask -TaskName "SkiPanel_Prix" -Confirm:$false

$ErrorActionPreference = "Stop"
$dossier = $PSScriptRoot
$python = (& py -3 -c "import sys; print(sys.executable)").Trim()

$reglages = New-ScheduledTaskSettingsSet -StartWhenAvailable -WakeToRun `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Hours 2) -MultipleInstances IgnoreNew

$action = New-ScheduledTaskAction -Execute $python -Argument "collect_prices.py" -WorkingDirectory $dossier
$declencheurs = @(
    (New-ScheduledTaskTrigger -Weekly -DaysOfWeek Wednesday -At "10:00"),
    (New-ScheduledTaskTrigger -Weekly -DaysOfWeek Wednesday -At "14:00")
)
Register-ScheduledTask -TaskName "SkiPanel_Prix" -Action $action -Trigger $declencheurs `
    -Settings $reglages -Description "Projet ski : releve hebdomadaire des prix des forfaits" -Force | Out-Null

$info = Get-ScheduledTask -TaskName "SkiPanel_Prix" | Get-ScheduledTaskInfo
Write-Host ("SkiPanel_Prix  prochaine execution : {0}" -f $info.NextRunTime)
