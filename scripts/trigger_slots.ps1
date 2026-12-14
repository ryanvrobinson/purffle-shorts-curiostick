# CurioStick slot triggers — Windows Task Scheduler.
#
# Registers one daily job per publishing slot, each running the slot's GitHub
# Actions workflow via `gh workflow run` with publish + Instagram opted in.
#
#   Slot 1 -> 06:00 IST (publishes 09:00 IST)
#   Slot 2 -> 11:00 IST (publishes 14:00 IST)
#   Slot 3 -> 16:00 IST (publishes 19:00 IST)
#
# These scheduled jobs are the PRIMARY trigger; the cron entries in
# .github/workflows/curiostick-slot-*.yml are the backup.
#
# Run once to register:  powershell -ExecutionPolicy Bypass -File scripts/trigger_slots.ps1
# List the tasks:        schtasks /query /tn "CurioStick Slot *" /fo table

$ErrorActionPreference = "Stop"

$slots = @(
    @{ Name = "CurioStick Slot 1"; Workflow = "curiostick-slot-1.yml"; Time = "06:00" },
    @{ Name = "CurioStick Slot 2"; Workflow = "curiostick-slot-2.yml"; Time = "11:00" },
    @{ Name = "CurioStick Slot 3"; Workflow = "curiostick-slot-3.yml"; Time = "16:00" }
)

foreach ($slot in $slots) {
    $action = New-ScheduledTaskAction -Execute "gh" `
        -Argument "workflow run $($slot.Workflow) -f publish=true -f instagram=true"
    $trigger = New-ScheduledTaskTrigger -Daily -At $slot.Time
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
        -StartWhenAvailable -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 5)
    $principal = New-ScheduledTaskPrincipal -UserId "$env:USERNAME" -LogonType S4U
    Register-ScheduledTask -TaskName $slot.Name -Action $action -Trigger $trigger `
        -Settings $settings -Principal $principal -Force | Out-Null
    Write-Host "Registered $($slot.Name) at $($slot.Time) IST -> $($slot.Workflow)"
}

Write-Host "`nRegistered CurioStick slot tasks:"
schtasks /query /tn "CurioStick Slot *" /fo table
