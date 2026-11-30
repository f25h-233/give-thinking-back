@echo off
rem Two independent switches for the think-fixup proxy. Runtime only: the next
rem request from a running session picks the change up, no restart.
rem
rem   switch-think-mode.cmd                       show both
rem   switch-think-mode.cmd mode retry            (default) inject only when a
rem                                               turn came back without thinking
rem   switch-think-mode.cmd mode first            inject on every turn, at tail
rem   switch-think-mode.cmd mode middle           inject on every turn, mid-chat
rem   switch-think-mode.cmd nudge A               wording set A (default)
rem   switch-think-mode.cmd nudge B               wording set B
rem
rem A/B is the cross of the two axes, e.g.  mode first + nudge B.
rem Every switch is written to the proxy log as kind=admin_mode / admin_nudge,
rem and every request record carries mode= and nudge_set=, so past data can be
rem split by strategy afterwards.
setlocal
set "PORT=18994"
set "AXIS=%~1"
set "VAL=%~2"
if "%AXIS%"=="" goto :show
if /i "%AXIS%"=="mode"  goto :m
if /i "%AXIS%"=="nudge" goto :n
echo usage: %~nx0 [mode retry^|first^|middle] [nudge A^|B]
exit /b 2
:show
powershell -NoProfile -Command ^
  "try { $r = Invoke-RestMethod -Uri 'http://127.0.0.1:%PORT%/__admin/mode' -TimeoutSec 5; Write-Host ('mode=' + $r.mode + '  nudge_set=' + $r.nudge_set); $i=1; foreach ($n in $r.nudges) { Write-Host ('  retry' + $i + ': ' + $n); $i++ } } catch { Write-Host ('[fail] ' + $_.Exception.Message); exit 1 }"
exit /b 0
:m
if "%VAL%"=="" (
  powershell -NoProfile -Command ^
    "try { $r = Invoke-RestMethod -Uri 'http://127.0.0.1:%PORT%/__admin/mode' -TimeoutSec 5; Write-Host ('mode=' + $r.mode + '  known=' + ($r.known_modes -join ',')) } catch { Write-Host ('[fail] ' + $_.Exception.Message); exit 1 }"
  exit /b 0
)
powershell -NoProfile -Command ^
  "try { $r = Invoke-RestMethod -Uri ('http://127.0.0.1:%PORT%/__admin/mode?set=' + '%VAL%' + '&note=manual') -TimeoutSec 5; Write-Host ('[ok] mode -> ' + $r.mode) } catch { Write-Host ('[fail] ' + $_.Exception.Message); exit 1 }"
exit /b 0
:n
if "%VAL%"=="" (
  powershell -NoProfile -Command ^
    "try { $r = Invoke-RestMethod -Uri 'http://127.0.0.1:%PORT%/__admin/nudge' -TimeoutSec 5; Write-Host ('nudge_set=' + $r.nudge_set + '  known=' + ($r.known_nudge_sets -join ',')) } catch { Write-Host ('[fail] ' + $_.Exception.Message); exit 1 }"
  exit /b 0
)
powershell -NoProfile -Command ^
  "try { $r = Invoke-RestMethod -Uri ('http://127.0.0.1:%PORT%/__admin/nudge?set=' + '%VAL%' + '&note=manual') -TimeoutSec 5; Write-Host ('[ok] nudge_set -> ' + $r.nudge_set) } catch { Write-Host ('[fail] ' + $_.Exception.Message); exit 1 }"
exit /b 0
