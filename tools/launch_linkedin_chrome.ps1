# 用交互式计划任务启动 LinkedIn Chrome，确保落在用户桌面会话（SessionId=1）
# agent 的 terminal 跑在 Session 0，Start-Process 拉起的窗口用户看不见

$bat = "C:\Users\Administrator\Desktop\外贸获客\tools\start_linkedin_chrome.bat"
$taskName = "LinkedInChrome"

# 清理同名旧任务
Unregister-ScheduledTask -TaskName $taskName -Confirm:$false -ErrorAction SilentlyContinue

$action = New-ScheduledTaskAction -Execute $bat
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive
Register-ScheduledTask -TaskName $taskName -Action $action -Principal $principal -Force | Out-Null
Start-ScheduledTask -TaskName $taskName

Write-Output "TASK_STARTED"

# 等 CDP 就绪（用 localhost，Chrome 150+ 只绑 [::1]）
$ok = $false
for ($i = 0; $i -lt 30; $i++) {
    Start-Sleep -Seconds 2
    try {
        $r = Invoke-WebRequest -Uri "http://localhost:9225/json/version" -TimeoutSec 3 -UseBasicParsing
        if ($r.StatusCode -eq 200) { $ok = $true; break }
    } catch { }
}

if ($ok) {
    Write-Output "CDP_OK"
    # 确认落在桌面会话
    Get-Process chrome -ErrorAction SilentlyContinue |
        Group-Object SessionId | ForEach-Object { Write-Output ("SESSION " + $_.Name + " count=" + $_.Count) }
} else {
    Write-Output "CDP_TIMEOUT"
}
