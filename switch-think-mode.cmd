@echo off
rem Two independent switches for the think-fixup proxy. Runtime only: the next
rem request from a running session picks the change up, no restart.
rem
rem   switch-think-mode.cmd                       show both
rem   switch-think-mode.cmd mode retry            (default) inject only when a
rem                                               turn came back without thinking
rem   switch-think-mode.cmd mode first            inject on every turn, at tail
rem   switch-think-mode.cmd mode middle           inject on every turn, mid-chat
rem   switch-think-mode.cmd nudge B               prose wording (default)
rem   switch-think-mode.cmd nudge C               tool-call wording (default
rem                                               for turns that failed on a
rem                                               bare tool_use)
rem
rem Set A was retired on 2026-12-03: its only measurement compared a 2.5-hour A
rem block against an 8-hour B block, which is upstream drift, not wording. A is
rem no longer accepted; lines still sitting in a live conversation are
rem recognised and replaced.
rem Every switch is written to the proxy log as kind=admin_mode / admin_nudge,
rem and every request record carries mode= and nudge_set=, so past data can be
rem split by strategy afterwards.
rem
rem For a real A/B run use OD_PROXY_AB=B,C instead: it alternates the arm per
rem REQUEST, which is the only design that survives upstream drift.
setlocal
set "PORT=18994"
set "AXIS=%~1"
set "VAL=%~2"
if "%AXIS%"=="" goto :show
if /i "%AXIS%"=="mode"  goto :m
if /i "%AXIS%"=="nudge" goto :n
echo usage: %~nx0 [mode retry^|first^|middle] [nudge B^|C]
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
