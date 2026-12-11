# planifier_taches.ps1 : cree les taches planifiees Windows du projet
#   - SkiPanel_Collecte     : collect.py a 08:00 et 17:00 (heure de l'ordinateur)
#   - SkiPanel_Verification : daily_check.py a 20:30 (controle + sauvegarde)
#
# Lancer depuis PowerShell, dans le dossier du projet :
#     powershell -ExecutionPolicy Bypass -File .\planifier_taches.ps1
# Supprimer les taches :
#     Unregister-ScheduledTask -TaskName "SkiPanel_*" -Confirm:$false

$ErrorActionPreference = "Stop"
$dossier = $PSScriptRoot
$python = (& py -3 -c "import sys; print(sys.executable)").Trim()

Write-Host "Python  : $python"
Write-Host "Dossier : $dossier"
Write-Host "Fuseau de l'ordinateur : $((Get-TimeZone).Id)  (doit etre 'Romance Standard Time' = Paris)"

# Reglages communs : rattrapage si l'heure est manquee, reveil de la veille,
# fonctionne sur batterie, 1 h maximum, jamais deux instances en meme temps.
$reglages = New-ScheduledTaskSettingsSet -StartWhenAvailable -WakeToRun `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Hours 1) -MultipleInstances IgnoreNew

$collecte = New-ScheduledTaskAction -Execute $python -Argument "collect.py" -WorkingDirectory $dossier
$declencheurs = @(
    (New-ScheduledTaskTrigger -Daily -At "08:00"),
    (New-ScheduledTaskTrigger -Daily -At "17:00")
)
Register-ScheduledTask -TaskName "SkiPanel_Collecte" -Action $collecte -Trigger $declencheurs `
    -Settings $reglages -Description "Projet ski : collecte skiinfo.fr (2 passages par jour)" -Force | Out-Null

$verif = New-ScheduledTaskAction -Execute $python -Argument "daily_check.py" -WorkingDirectory $dossier
Register-ScheduledTask -TaskName "SkiPanel_Verification" -Action $verif `
    -Trigger (New-ScheduledTaskTrigger -Daily -At "20:30") `
    -Settings $reglages -Description "Projet ski : verification quotidienne + sauvegarde" -Force | Out-Null

Get-ScheduledTask -TaskName "SkiPanel_*" | ForEach-Object {
    $info = $_ | Get-ScheduledTaskInfo
    Write-Host ("{0,-24} prochaine execution : {1}" -f $_.TaskName, $info.NextRunTime)
}
