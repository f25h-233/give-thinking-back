@echo off
rem Start the thinking-fixup proxy daemon.
rem
rem Edit the two lines below for your own relays. Each entry is
rem <local-port>=<upstream-host>; the upstream scheme defaults to https.
rem
rem Keep one port per relay so switching providers in your client does not
rem require restarting anything.

set "OD_PROXY_ROUTES=18997=relay-a.example.com,18996=relay-b.example.com"

rem Optional tuning (defaults shown):
rem   OD_PROXY_EMPTY_RETRIES=2      retries when reasoning comes back empty (at most 3 sends)
rem   OD_PROXY_TOOL_RETRY_MAX=2     retries for a turn that called a tool with no reasoning
rem   OD_PROXY_RETRY_MAX_INPUT=0    0 = no size gate; set a token count to skip huge prompts
rem   OD_PROXY_ABORT_TEXT_MIN=20    abort once this much text streamed with no thinking
rem   OD_PROXY_DECIDE_TIMEOUT=180   stop waiting for a stalled upstream
rem   OD_PROXY_ABORT_MAX_INPUT=0    >0 = do not cut blind streams above this prompt size
rem   OD_PROXY_TOOL_NUDGE_SET=C     wording set for tool-failure turns (B = prose, C = tool)
rem   OD_PROXY_LONG_TEXT_OK / OD_PROXY_DRAIN_* : see example.env

start "" pythonw -I "%~dp0relay_think_fix.py"
