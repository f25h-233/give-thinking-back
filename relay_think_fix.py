#!/usr/bin/env python
"""Anthropic-protocol "thinking fixup" proxy for relay providers.

Sits on 127.0.0.1, forwards /v1/messages to a chosen upstream, and fixes three
relay-side problems that make deepseek/glm models look like they never think:

  1. redacted_thinking with readable text.
     Some relays stream readable reasoning inside a `redacted_thinking` SSE
     block.  Claude Code's schema for that block is `{type, data}` only, so
     the `thinking_delta` text is discarded.
     -> rewrite `content_block_start` redacted_thinking into `thinking`
        (signature borrowed from the relay's opaque id).

  2. reasoning dropped on tool-result turns.
     Measured on relay-b.example.com / relay-a.example.com (deepseek-v4.1-flash) and
     relay-c.example.com (glm-5.3-flash): when the last user turn is a
     bare `tool_result`, upstream `reasoning_tokens` is 0 - the model really
     skips reasoning.  Appending a short instruction restores it.
     -> opt-in: append that nudge when the tail is a pure tool_result turn.

     The nudge goes into the TOP-LEVEL `system` field, never into `messages`.
     Anthropic's messages array allows only user/assistant; a `role:"system"`
     entry there is invalid, and relays that translate to OpenAI flatten it
     into a user turn - the model then reads it as the human talking, which
     showed up as the nudge text arriving as a user message turn after turn.
     A top-level system block becomes an OpenAI system message, which is what
     an operator instruction is supposed to be.
     Set OD_PROXY_INJECT_TARGET=messages for the old (broken) shape.

  3. empty reasoning even after the nudge (shell turns: thinking_chars<=1,
     reasoning_tokens<=1).  Measured ~2/10 injected turns on relay.
     -> when a nudge was injected for this request, buffer the response up to
        the point where the thinking block is decided; if it came back empty,
        retry the upstream once with a stronger instruction.  Only injected
        (tool-result) turns are buffered, so ordinary turns stream untouched.

Upstreams: each instance serves ONE upstream, set by OD_PROXY_UPSTREAM.
To cover several relays run one instance per port (see od_think_proxy.bat), or
use OD_PROXY_ROUTES for a small port->upstream table (see below).

Env:
  OD_PROXY_PORT            default 18997
  OD_PROXY_UPSTREAM        upstream host, scheme optional. Default relay-b.example.com
  OD_PROXY_LOG             default <this dir>/.cache/od_proxy.jsonl ("0" disables)
  OD_PROXY_REFLECT         default 1: append the narration nudge to every
                           request except progress-summary/title turns.
                           Set 0 to disable, or set custom text.
  OD_PROXY_INJECT_ROLE     "system" (default) / "user"
  OD_PROXY_EMPTY_RETRY     default 1: retry a turn that came back without
                           reasoning
  OD_PROXY_THINK_MIN       default 3: thinking chars that count as reasoning.
                           ONE threshold for both "did it think?" and "may I
                           release?" - these used to be two knobs (10 and 3),
                           so a 5-char block was empty for the retry decision
                           and non-empty for the release decision.
  OD_PROXY_EMPTY_RETRIES   default 2: retries per request, so at most 3 sends
  OD_PROXY_TOOL_RETRY_MAX  default 2: retries for a turn that called a tool
                           with no reasoning (in the 700+ message band every
                           failed retry is a tool call)
  OD_PROXY_TOOL_NUDGE_SET  default C: wording set used for tool-failure turns
                           (B = prose wording, C = tool-call wording)
  OD_PROXY_AB              empty: set to "B,C" to alternate the wording set per
                           request and log ab_arm= on every record. Per-request
                           alternation is the only A/B that survives upstream
                           drift; block-level A-then-B does not.
  OD_PROXY_RETRY_MAX_INPUT default 0: 0 = no size gate, retry any prompt.
                           Set a positive token count to re-enable the old cap.
  OD_PROXY_EARLY_RELEASE   default 3: thinking chars that prove the block is
                           non-empty, so the response can be released early
  OD_PROXY_ABORT_TEXT_MIN  default 20: text chars that, together with no
                           thinking, prove the model is answering blind. The
                           response is then dropped and retried. This path is
                           NOT limited by OD_PROXY_RETRY_MAX_INPUT: the prompt
                           is a cache hit and only a few dozen output tokens
                           are thrown away.
  OD_PROXY_DECIDE_TIMEOUT  default 180: seconds to wait for a response to
                           finish before passing it through unjudged
  OD_PROXY_ROUTES          optional "port=host,port=host" table
"""
import http.server
import http.client
import json
import os
import socket
import ssl
import sys
import threading
import time

PORT = int(os.environ.get('OD_PROXY_PORT', '18997'))
UPSTREAM = os.environ.get('OD_PROXY_UPSTREAM', 'relay-b.example.com')
LOG_PATH = os.environ.get(
    'OD_PROXY_LOG',
    os.path.join(os.path.dirname(os.path.abspath(__file__)), '.cache', 'od_proxy.jsonl'))

# The commanding form. Imperative, names the field it must write to,
# forbids the failure mode, and spells out what the reasoning must contain.
# Measured (n=10/arm, ProviderX): verbatim repetition raises median
# reasoning tokens 156 -> 245, so this is injected twice from the start
# rather than only on a retry.
# Short and spoken, the way a human actually prods a model mid-task. Measured
# on the same prefix: a 700-char commanding block did NOT beat no injection,
# while a 6-char line took the turn from 43% to 90%. Long wording dilutes.
# Every level is worded differently on purpose - repeating one sentence is
# what failed before.
# Wording note: every line must name the ACTION as the required outcome and
# forbids stopping to re-confirm. 先想想再动手-style lines get read as "analysis
# is what is wanted here" - the model keeps re-analysing and never executes.
# Two candidate sets of retry lines, switchable at runtime for A/B.
#
# Hard rule: a retry line must NEVER claim the model failed to think. Wording
# like 你还没分析呢 / 又跳过了思考 makes the model throw away a plan the user
# already approved and start over.
#
# Both sets are short, escalate in strength, and name DOING as the outcome.
#
# RETIRED: set A ("想清楚就直接动手做" / "现在动手执行") is no longer
# selectable. Its lines moved to NUDGE_MARKS so a conversation that already
# carries one is still recognised and REPLACED instead of getting a second
# nudge appended on top (see _is_nudge).
NUDGE_SETS = {
    # B: split the two jobs explicitly - reasoning goes in the thinking field,
    #    the visible text carries only the action taken.
    #    Applied to a turn that failed as TEXT (no reasoning, wrote prose).
    'B': (
        '推理放进 thinking，正文只写实际执行的动作。',
        'thinking 里想清楚，正文里直接做，不要复述分析。',
        '分析留在 thinking 里，现在就执行。',
    ),
    # C: for a turn that failed as a TOOL CALL.
    #
    # Why a separate set at all: measured over 2080 production
    # requests, every single failed retry in the 700+ message band was
    # no_thinking_tool - a bare ('tool_use',) block, 344 of 344. Not one
    # failure was blind prose. B's wording ("正文只写实际执行的动作") is
    # vacuously satisfied by a tool call, which has no visible text at all,
    # so B cannot address this failure mode - it may even encourage it.
    #
    # These lines gate the CALL instead of describing the output shape, and
    # they stay forward-looking: an accusatory line ("你还没分析呢") was
    # measured to make the model re-litigate plans it had already settled.
    'C': (
        '动手前先在 thinking（思维链）里想清楚要做什么，但不要在正文里描述工具意图。',
        '调工具之前，先在 thinking（思维链）里说明为什么调它，但不要在正文里描述工具意图。',
        '先读工具返回，在 thinking（思维链）里把下一步想清楚，再调用，但不要在正文里描述工具意图。',
    ),
}
# --- persisted runtime state -------------------------------------------
# A switch made with switch-think-mode.cmd used to live only in memory, so any
# restart quietly reverted it to the defaults - a silent behaviour change.
# Both axes are now saved next to this script and re-read on start.
STATE_PATH = os.environ.get('OD_PROXY_STATE') or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), 'proxy_state.json')


def load_state():
    try:
        with open(STATE_PATH, encoding='utf-8') as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def save_state(**kw):
    d = load_state()
    d.update(kw)
    try:
        with open(STATE_PATH, 'w', encoding='utf-8') as f:
            json.dump(d, f, ensure_ascii=False, indent=1)
        return True
    except Exception:
        return False


_state = load_state()

# Precedence: explicit env var > persisted state > built-in default.
# The env var wins so a deliberate one-off run can override the saved choice.
#
# B is the default now that A is retired. A profile that still has
# {"nudge_set": "A"} saved falls through the `not in NUDGE_SETS` branch below,
# so an existing state file upgrades silently instead of crashing.
NUDGE_SET = (os.environ.get('OD_PROXY_NUDGE_SET') or _state.get('nudge_set') or 'B').strip().upper()
if NUDGE_SET not in NUDGE_SETS:
    NUDGE_SET = 'B'
NUDGE_LINES = NUDGE_SETS[NUDGE_SET]
DEFAULT_NUDGE = NUDGE_LINES[0]
# Wording used for a turn that failed because it called a tool with no
# reasoning. Set to C by default; OD_PROXY_TOOL_NUDGE_SET=off disables the
# tool-specific wording and falls back to NUDGE_LINES, which is what the
# next A/B will want as its control arm.
TOOL_NUDGE_SET = (os.environ.get('OD_PROXY_TOOL_NUDGE_SET') or 'C').strip().upper()
if TOOL_NUDGE_SET not in NUDGE_SETS:
    TOOL_NUDGE_SET = 'C'
TOOL_NUDGE_LINES = NUDGE_SETS[TOOL_NUDGE_SET]
# --- per-request interleaved A/B ------------------------------------------
#
# A/B by BLOCK is still a sequential design: upstream drift between blocks is
# larger than the effect. Alternate arm at REQUEST level instead, so both arms
# see the same upstream conditions minute by minute.
#
# OD_PROXY_AB=<armA>,<armB> enables it. Each request picks an arm by a
# counter, which alternates strictly, so a burst of 40 requests splits 20/20
# rather than landing on whichever arm the clock happened to favour.
# The chosen set overrides both NUDGE_SET and TOOL_NUDGE_SET for that request,
# and the log gets `ab_arm=A|B` so the data can be split afterwards without
# relying on block boundaries.
AB_ARMS = tuple(
    s.strip().upper()
    for s in (os.environ.get('OD_PROXY_AB', '') or '').split(',')
    if s.strip().upper() in NUDGE_SETS
)[:2]
AB_ENABLED = len(AB_ARMS) == 2
_ab_lock = threading.Lock()
_ab_counter = 0


def ab_pick():
    """Return (arm_name, nudge_lines) for the next request, or (None, None).

    Strict alternation, counted per request, shared across the process' ports
    so a turn served on 18997 and the next on 18996 still form an A,B,A,B run.
    """
    global _ab_counter
    if not AB_ENABLED:
        return None, None
    with _ab_lock:
        _ab_counter += 1
        name = AB_ARMS[_ab_counter % 2]
    return name, NUDGE_SETS[name]
_refl_env = os.environ.get('OD_PROXY_REFLECT', '1').strip()
if _refl_env in ('0', '', 'off', 'false', 'no'):
    REFLECT_TEXT = None
elif _refl_env in ('1', 'on', 'true', 'yes'):
    REFLECT_TEXT = DEFAULT_NUDGE
else:
    REFLECT_TEXT = _refl_env
# When appending into `messages`, the turn MUST be `user` - Anthropic's array
# allows only user/assistant, and a role:"system" entry is what made an earlier
# version send the nudge as a system message that the relay hoisted out of the
# conversation entirely.
INJECT_ROLE = os.environ.get('OD_PROXY_INJECT_ROLE', 'user').strip().lower()
if INJECT_ROLE not in ('system', 'user'):
    INJECT_ROLE = 'system'
# Measured (n=30 per arm, 62-msg / 328k-token prefix, same wording):
#   no injection                        43%
#   short line appended to `system`     50%
#   same short line appended to messages 90%
#   bad turn + line appended to messages 93%
# The relay treats `system` as background and largely ignores it; a trailing
# user turn in `messages` is something the model has to answer. Default flipped.
INJECT_TARGET = os.environ.get('OD_PROXY_INJECT_TARGET', 'messages').strip().lower()
if INJECT_TARGET not in ('system', 'messages'):
    INJECT_TARGET = 'messages'

# Three strategies, switchable at runtime via /__admin/mode?set=...
#
#   retry    (default) leave the first send alone; only when a turn came back
#            without reasoning, append a short user line and try again.
#            Measured: first shot 43%, after retry 93%.
#   first    put the same short line on the last user turn from the start, so
#            every turn carries it. Measured: 90% on the first shot.
#   middle   insert the line in the MIDDLE of the conversation instead of at
#            the tail, so the transcript does not end with two user turns in a
#            row. Same intent, different placement.
MODES = ('retry', 'first', 'middle')
MODE = (os.environ.get('OD_PROXY_MODE') or _state.get('mode') or 'retry').strip().lower()
if MODE not in MODES:
    MODE = 'retry'
EMPTY_RETRY = os.environ.get('OD_PROXY_EMPTY_RETRY', '1').strip().lower() not in (
    '0', '', 'off', 'false', 'no')
# ONE threshold, used for both questions: "did it think?" and "may I release?".
#
# There used to be two knobs (EMPTY_MIN=10, EARLY_RELEASE=3) with the same job.
# A 5-char thinking block therefore counted as EMPTY for the retry decision and
# as NON-EMPTY for the release decision - the same response was both a failure
# and a success depending on which line asked. Collapsed to one number.
try:
    THINK_MIN = int(os.environ.get('OD_PROXY_THINK_MIN',
                                   os.environ.get('OD_PROXY_EARLY_RELEASE', '3')))
except ValueError:
    THINK_MIN = 3
EMPTY_MIN = THINK_MIN
try:
    EMPTY_RETRIES = int(os.environ.get('OD_PROXY_EMPTY_RETRIES', '2'))
except ValueError:
    EMPTY_RETRIES = 2
# Retry cap is a count, not a size: EMPTY_RETRIES retries on top of the first
# attempt, so at most EMPTY_RETRIES+1 prompts are ever sent for one turn.
# Default 2: measured 91.6% of recovered turns come back on
# the first retry, 7.0% on the second, 1.5% on the third (n=2079, B wording).
# A fourth send bought 0.7pp of extra thinking rate - not worth the cost.
#
# The old size gate (skip retries above N tokens) is gone - see _retry_allowed.
# Kept as a knob only for callers that explicitly want the old behaviour.
try:
    EMPTY_RETRY_MAX_INPUT = int(os.environ.get('OD_PROXY_RETRY_MAX_INPUT', '0'))
except ValueError:
    EMPTY_RETRY_MAX_INPUT = 0
EARLY_RELEASE = THINK_MIN
# How much answer text may arrive with zero reasoning before the turn is
# declared blind.
#
# A model writes its reasoning first and its answer second; there is no such
# thing as a model that drafts the answer and then reasons about it. So text
# with no reasoning is not a slow turn - it is a turn that skipped reasoning.
# The threshold exists only to absorb a stray formatting/whitespace delta
# before the thinking block opens, not because late reasoning is expected.
#
# LONG_TEXT_OK is the PATIENCE CAP when the request declares tools: a text
# preamble may be a tool call in disguise, so the text-based reject waits for
# the tool block - but only this long. Past it the turn is treated as blind
# prose and retried. It does NOT mean "long answer, skip the retry": a blind
# turn is retried at any length.
try:
    LONG_TEXT_OK = int(os.environ.get('OD_PROXY_LONG_TEXT_OK', '2000'))
except ValueError:
    LONG_TEXT_OK = 2000
# Retries allowed for a turn that called a tool without reasoning first.
#
# Over the full 2080-request B-version sample:
#   - every failed retry in the 700+ message band was a tool call (344/344),
#     so tool turns are the ONLY thing left to fix at long context;
#   - of the 61 long-context requests that reached a 2nd retry, 12 (19.7%)
#     still produced reasoning. Not great, but not the ~0 a smaller sample implied.
# A second retry on a tool turn costs one extra full-prompt send only when the
# 2nd attempt also came back blind, and it is the only lever that does not
# require new wording.
try:
    TOOL_RETRY_MAX = int(os.environ.get('OD_PROXY_TOOL_RETRY_MAX', '2'))
except ValueError:
    TOOL_RETRY_MAX = 2
# Above this prompt size the proxy DOES NOT abort early, even on a blind turn.
#
# Measured from a billing statement: aborted attempts showed
# cache_read=0 and cost 47x the completed ones (Y0.082 vs Y0.0017 on a 546k
# prompt). The prompt is already billed at message_start, so cutting the stream
# saves nothing - it only prevents the cache from being written, which makes
# EVERY following turn of that session full price as well. A session that gets
# aborted every turn never builds a cache at all.
#
# Under this limit aborting is still free-ish (the prompt is small and the
# retry is cheap), so small turns keep the fast blind-cut behaviour.
# Above this prompt size the proxy does NOT cut a blind stream short.
#
# Measured against a live relay, same body both times:
#   completed   message_delta  input=44,073  cache_read=44,032   billed cheap
#   aborted     message_start  input=49,284  cache_read=0         billed full
#
# message_start is emitted before the relay has resolved the cache, so an
# aborted stream never reaches the message_delta that carries the real
# cache_read - and the relay bills it as a full-price uncached prompt. The
# cache itself is fine (the next request still hit 44,032), so aborting costs
# full price once per attempt without breaking anything downstream.
#
# Below the limit a prompt is cheap enough that a full-price abort is noise, so
# small turns keep the fast cut.
try:
    ABORT_MAX_INPUT = int(os.environ.get('OD_PROXY_ABORT_MAX_INPUT', '0'))
except ValueError:
    ABORT_MAX_INPUT = 0
# How much of a discarded response to read before giving up on getting the
# relay's real usage. See _drain.
try:
    DRAIN_MAX_CHARS = int(os.environ.get('OD_PROXY_DRAIN_MAX_CHARS', '512000'))
except ValueError:
    DRAIN_MAX_CHARS = 8000
try:
    DRAIN_TIMEOUT = float(os.environ.get('OD_PROXY_DRAIN_TIMEOUT', '120'))
except ValueError:
    DRAIN_TIMEOUT = 60.0
try:
    ABORT_TEXT_MIN = int(os.environ.get('OD_PROXY_ABORT_TEXT_MIN', '20'))
except ValueError:
    ABORT_TEXT_MIN = 20
try:
    DECIDE_TIMEOUT = float(os.environ.get('OD_PROXY_DECIDE_TIMEOUT', '180'))
except ValueError:
    DECIDE_TIMEOUT = 180.0

def nudge_for(level, tool_failed=False, lines=None, tool_lines=None):
    """The nudge for retry `level`, 0-based.

    Level 0 is the default injection. Each later level is a DIFFERENT sentence,
    not a louder copy of the same one, because identical retries were measured
    to recover far less than fresh wording.

    `tool_failed` picks the wording set: a turn that failed by calling a tool
    with no reasoning gets the tool lines, everything else gets the prose
    lines. The two failure modes are disjoint in the measured data (all 344
    failed retries in the 700+ band were tool calls, none were blind prose),
    and the wording that addresses one does nothing for the other.

    `lines` / `tool_lines` override the process defaults for ONE request, which
    is how the interleaved A/B works: the arm is chosen per request and must
    not be stored in a global, or two threads would swap each other's wording
    mid-flight.
    """
    chosen = (tool_lines if tool_failed else lines)
    if chosen is None:
        chosen = TOOL_NUDGE_LINES if tool_failed else NUDGE_LINES
    i = min(max(0, int(level)), len(chosen) - 1)
    return chosen[i]
# Raw SSE capture. Set OD_PROXY_RAW_DUMP to a port ("18994") or "all".
# Every upstream SSE frame is written verbatim to <dir>/raw-<port>-<time>.jsonl
# so a turn that looks empty in the stats can be inspected byte for byte.
RAW_DUMP = os.environ.get('OD_PROXY_RAW_DUMP', '').strip()
RAW_DUMP_DIR = os.environ.get('OD_PROXY_RAW_DIR') or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), '.cache', 'raw')
# Every wording this proxy has ever injected, so a body carrying an older
# nudge is still recognised and REPLACED rather than having a second one
# appended on top of it.
NUDGE_MARKS = (
    '先分析工具输出',
    '先完整推理工具返回了什么',
    '【强制】每次回复必须先在 thinking 字段',
    '先想想再动手',
    '你还没分析呢',
    '又跳过了思考',
    # Retired set A. A live conversation can still be carrying one of these
    # from before; they must be recognised so the retry REPLACES
    # them rather than appending a second, contradictory user turn.
    '想清楚就直接动手做',
    '想好了立刻执行，不要停下来复述计划',
    '现在动手执行',
    # Older C wording. Kept so a conversation still
    # carrying one is recognised and REPLACED instead of stacking.
    '动手前先在 thinking 里想清楚要做什么。',
    '调工具之前，先在 thinking 里说明为什么调它。',
    '先读工具返回，把下一步想清楚，再调用。',
)
NUDGE_MARK = NUDGE_MARKS[0]
STRONG_MARK = NUDGE_MARKS[1]

_lock = threading.Lock()


def norm_upstream(u):
    u = (u or '').strip()
    if u.startswith('http://'):
        return 'http:' + u[len('http://'):]
    if u.startswith('https://'):
        return 'https:' + u[len('https://'):]
    return 'https:' + u


def parse_routes(raw):
    routes = []
    for part in (raw or '').split(','):
        part = part.strip()
        if not part or '=' not in part:
            continue
        port, host = part.split('=', 1)
        try:
            routes.append((int(port.strip()), norm_upstream(host)))
        except ValueError:
            continue
    return routes


def log(rec):
    """Append one record, unconditionally. Never rotates, never truncates.

    This used to roll over at 5 MB, keeping exactly one previous file. That
    was a bad trade: a long-context dataset is worthless in fragments, and the
    whole point of the log is to estimate a stable recovery rate over weeks.
    Rotating at 5 MB destroyed every record older than the last day, and the
    replacement file held only whatever happened since. A day of heavy use is
    ~3-5 MB, so the window was almost exactly one day.

    Disk is ~250 bytes per turn; a year of heavy use is a few hundred MB. If
    that ever matters, archive with an external tool on a schedule - do not
    make the proxy silently forget.
    """
    if LOG_PATH in ('0', '', 'off'):
        return
    try:
        d = os.path.dirname(LOG_PATH)
        if d:
            os.makedirs(d, exist_ok=True)
        with _lock:
            with open(LOG_PATH, 'a', encoding='utf-8') as f:
                f.write(json.dumps(rec, ensure_ascii=False) + '\n')
    except Exception:
        pass


def rewrite(j):
    """redacted_thinking -> thinking, preserving the streamed text."""
    if j.get('type') == 'content_block_start':
        cb = j.get('content_block') or {}
        if cb.get('type') == 'redacted_thinking':
            sig = cb.get('data') or cb.get('signature') or 'od-proxy-sig'
            cb['type'] = 'thinking'
            cb['thinking'] = cb.get('thinking') or ''
            cb['signature'] = sig
            cb.pop('data', None)
            return True
    return False


def _usage_reasoning_tokens(u):
    if not isinstance(u, dict):
        return None
    bu = u.get('billing_usage') or {}
    ou = (bu.get('openai_usage') or {}) if isinstance(bu, dict) else {}
    rt = ((ou.get('completion_tokens_details') or {}).get('reasoning_tokens')
          if isinstance(ou, dict) else None)
    if rt is None:
        rt = (u.get('output_tokens_details') or {}).get('reasoning_tokens')
    return rt


def sse_stats(j, stats):
    t = j.get('type')
    if t == 'content_block_start':
        bt = (j.get('content_block') or {}).get('type')
        stats['blocks'].append(bt)
        if bt == 'tool_use':
            stats['tool_uses'] = stats.get('tool_uses', 0) + 1
    elif t == 'content_block_delta':
        d = j.get('delta') or {}
        if d.get('type') == 'thinking_delta':
            stats['thinking_chars'] += len(d.get('thinking') or '')
        elif d.get('type') == 'text_delta':
            stats['text_chars'] += len(d.get('text') or '')
    elif t == 'message_delta':
        u = j.get('usage') or {}
        rt = _usage_reasoning_tokens(u)
        if rt is not None:
            stats['reasoning_tokens'] = rt
        # Cache accounting. Without these two numbers there is no way to tell a
        # cheap turn from a full-price one after the fact.
        for src, dst in (('cache_read_input_tokens', 'cache_read'),
                         ('cache_creation_input_tokens', 'cache_write'),
                         ('input_tokens', 'input_tokens')):
            v = u.get(src)
            if v is None:
                v = ((u.get('billing_usage') or {}).get('openai_usage') or {}).get(src)
            if v is not None:
                stats[dst] = v
    elif t == 'message_start':
        u = (j.get('message') or {}).get('usage') or {}
        for src, dst in (('cache_read_input_tokens', 'start_cache_read'),
                         ('input_tokens', 'start_input')):
            v = u.get(src)
            if v is not None:
                stats[dst] = v


def raw_dump(port, text):
    """Append one upstream frame to the raw capture file, if enabled."""
    if not RAW_DUMP:
        return
    if RAW_DUMP not in ('all', str(port)):
        return
    try:
        os.makedirs(RAW_DUMP_DIR, exist_ok=True)
        fn = os.path.join(RAW_DUMP_DIR, 'raw-%s-%s.jsonl' % (
            port, time.strftime('%Y%m%d-%H%M')))
        with _lock:
            with open(fn, 'a', encoding='utf-8') as f:
                f.write(text + chr(10))
    except Exception:
        pass


def _rough_input_tokens(req):
    """Rough input size in tokens (chars/3), enough for a cost gate."""
    try:
        return len(json.dumps(req, ensure_ascii=False)) // 3
    except Exception:
        return 0


def _retry_allowed(req):
    """Whether this request may be retried at all.

    There used to be a size gate here: prompts over OD_PROXY_RETRY_MAX_INPUT
    were never retried, on the reasoning that re-sending half a million tokens
    for one shot at a maybe is bad value. Dropped deliberately:
    a blind turn is not a "maybe" - it is a destroyed session. A few of them
    in a row and the task is unrecoverable, which costs far more than the
    retried prompt ever could.

    Set OD_PROXY_RETRY_MAX_INPUT to a positive number to restore the gate.
    """
    if not EMPTY_RETRY:
        return False
    if EMPTY_RETRY_MAX_INPUT > 0:
        return _rough_input_tokens(req) <= EMPTY_RETRY_MAX_INPUT
    return True


def _texts_of(msg):
    c = msg.get('content')
    if isinstance(c, str):
        return [c]
    out = []
    if isinstance(c, list):
        for b in c:
            if isinstance(b, dict) and b.get('type') == 'text':
                out.append(b.get('text') or '')
    return out


def _system_texts(req):
    s = req.get('system')
    if isinstance(s, str):
        return [s]
    out = []
    if isinstance(s, list):
        for b in s:
            if isinstance(b, dict) and b.get('type') == 'text':
                out.append(b.get('text') or '')
    return out


def _append_system_block(req, text):
    """Append a text block to the top-level `system` field.

    Appended AFTER any existing block, so Claude Code's cache_control
    breakpoints stay untouched: the cached prefix is unchanged.
    """
    s = req.get('system')
    if s is None:
        req['system'] = [{"type": "text", "text": text}]
        return True
    if isinstance(s, str):
        req['system'] = [{"type": "text", "text": s},
                         {"type": "text", "text": text}]
        return True
    if isinstance(s, list):
        req['system'] = list(s) + [{"type": "text", "text": text}]
        return True
    return False


# The one kind of turn that is SUPPOSED to produce no reasoning is the
# progress-summary / title request: "Describe your most recent action in 3-5
# words ... Do not use tools". Answering that in ten tokens is correct
# behaviour, and retrying it re-sends the whole conversation - measured at
# 271k input tokens - to buy reasoning it was told not to produce.
#
# Nothing else is exempt. Every other turn gets the narrated-reasoning nudge.
SUMMARY_MARKERS = (
    'most recent action',
    '3-5 words',
    'say something NEW',
    'using present tense',
    'Write a short title',
)


def _last_user_text(req):
    """Text of the last text-bearing user turn, or ''."""
    msgs = req.get('messages') or []
    for m in reversed(msgs):
        if not isinstance(m, dict) or m.get('role') != 'user':
            continue
        c = m.get('content')
        if isinstance(c, str):
            if c.strip():
                return c
            continue
        if isinstance(c, list):
            parts = [b.get('text') or '' for b in c
                     if isinstance(b, dict) and b.get('type') == 'text']
            joined = '\n'.join(parts)
            if joined.strip():
                return joined
    return ''


def is_summary_request(req):
    """True only for the progress-summary / title turns.

    Deliberately narrow: it matches the boilerplate of that one prompt and
    nothing else. Used to SKIP both the nudge and the retry, because those
    turns are not blind - they are doing exactly what they were asked to do.
    """
    tail = _last_user_text(req)
    if not tail:
        return False
    hits = sum(1 for mk in SUMMARY_MARKERS if mk in tail)
    return hits >= 2 or 'most recent action' in tail


def _inject_tail(req, text):
    req.setdefault('messages', []).append(
        {"role": INJECT_ROLE, "content": [{"type": "text", "text": text}]})
    return True


def _inject_middle(req, text):
    """Insert the line in the middle of the conversation.

    Appending to the tail leaves two user turns in a row, which some relays
    merge and some models read as the user talking twice. Dropping it in at a
    turn boundary further back keeps the tail shape natural.
    """
    msgs = req.get('messages') or []
    if len(msgs) < 4:
        return _inject_tail(req, text)
    # a turn boundary = an index where messages[i] is user and messages[i-1]
    # is assistant, i.e. NOT a tool_result answer to the assistant just above
    cands = [i for i in range(2, len(msgs) - 1)
             if msgs[i].get('role') == INJECT_ROLE
             and msgs[i - 1].get('role') != 'assistant']
    if not cands:
        # fall back to the last third, which is still "earlier than the tail"
        cands = [max(2, len(msgs) * 2 // 3)]
    i = cands[len(cands) // 2]
    msgs.insert(i, {"role": INJECT_ROLE,
                    "content": [{"type": "text", "text": text}]})
    return True


def maybe_inject_reflection(req, text=None):
    """Inject on the first send, in the modes that do that.

    `text` overrides the process-wide REFLECT_TEXT for one request; it is how
    a per-request A/B arm reaches the injection without touching a global.
    """
    if not isinstance(req, dict):
        return False
    if text is None:
        text = REFLECT_TEXT
    if not text:
        return False
    if MODE == 'retry':
        return False
    if is_summary_request(req):
        return False
    if MODE == 'middle':
        return _inject_middle(req, text)
    return _inject_tail(req, text)



# ---------- byte-preserving injection ----------
#
# Every injection used to go through json.loads -> json.dumps, which re-writes
# the WHOLE body. Measured on a real Claude Code request: that
# round-trip changes 30,197 bytes (json.dumps defaults to ", " and ": ", the
# client sends compact JSON). The relay's prompt cache is matched on the
# request prefix, so a body whose bytes differ from the previous turn's never
# hits - every turn is billed at full price, 47x a cached one.
#
# So injection now edits the raw bytes: find the `messages` array, splice one
# element in at its end, leave every other byte exactly as the client sent it.
_MSG_TAIL = ',"content":[{"type":"text","text":%s}]}'


def _json_str(text):
    return json.dumps(text, ensure_ascii=False)


def _find_messages_array(s):
    """Return (open_idx, close_idx) of the top-level messages array, or None."""
    i = s.find('"messages"')
    if i < 0:
        return None
    j = s.find('[', i)
    if j < 0:
        return None
    depth = 0
    in_str = False
    esc = False
    k = j
    while k < len(s):
        c = s[k]
        if in_str:
            if esc:
                esc = False
            elif c == chr(92):
                esc = True
            elif c == '"':
                in_str = False
        else:
            if c == '"':
                in_str = True
            elif c == '[':
                depth += 1
            elif c == ']':
                depth -= 1
                if depth == 0:
                    return j, k
        k += 1
    return None


def raw_append_message(body, role, text):
    """Append {role, content:[text]} to messages without touching other bytes."""
    try:
        s = body.decode('utf-8')
    except Exception:
        return None
    rng = _find_messages_array(s)
    if rng is None:
        return None
    j, k = rng
    elem = '{"role":"%s"%s' % (role, _MSG_TAIL % _json_str(text))
    if s[j + 1:k].strip():
        out = s[:k] + ',' + elem + s[k:]
    else:
        out = s[:j + 1] + elem + s[k:]
    return out.encode('utf-8')


def raw_replace_message(body, old, new, role='user'):
    """Replace a WHOLE nudge MESSAGE in `messages`, not a substring anywhere.

    The old helper replaced the first occurrence of the nudge text anywhere in
    the raw bytes, which is wrong in two ways that both cost retries:

    1. The text is not private to `messages`. A model that quotes the nudge in
       its own thinking block ("the user said: ...") puts it into the assistant
       history too, and that history is sent back on every later turn. The
       first occurrence in the body was then that quote, and the replace hit
       the transcript instead of the injected message.
    2. When the message already carried exactly `new`, `body.replace(old, new)`
       returned the body unchanged (old != new but the target text is a
       different line), or `replace(new, new)` returned it unchanged too. The
       caller then saw `new_body == body` and silently skipped the retry.

    This matches the exact element the proxy appends - a user message whose
    content is a single text block - and swaps the whole element. If a body
    carries two of them (stacked by an older version), the LAST one wins,
    because that is the one this proxy owns at the tail of the conversation.
    """
    try:
        s = body.decode('utf-8')
    except Exception:
        return None
    elem = '{"role":"%s"%s' % (role, _MSG_TAIL % _json_str(old))
    newelem = '{"role":"%s"%s' % (role, _MSG_TAIL % _json_str(new))
    pos = s.rfind(elem)
    if pos < 0:
        return None
    return (s[:pos] + newelem + s[pos + len(elem):]).encode('utf-8')


def raw_has_message(body, text, role='user'):
    """Whether `messages` (not the transcript at large) carries our nudge."""
    try:
        s = body.decode('utf-8')
    except Exception:
        return False
    return ('{"role":"%s"%s' % (role, _MSG_TAIL % _json_str(text))) in s


def raw_replace_text(body, old, new):
    """Replace OUR OWN injected nudge text in place, byte for byte.

    Kept for legacy bodies. Prefer raw_replace_message: a bare substring hit
    can land inside an assistant thinking block that merely quotes the nudge.
    """
    try:
        ob = old.encode('utf-8')
        nb = new.encode('utf-8')
    except Exception:
        return None
    if ob not in body:
        return None
    return body.replace(ob, nb, 1)


def raw_has_nudge(body):
    try:
        s = body.decode('utf-8')
    except Exception:
        return False
    return any(line in s for line in _all_nudge_lines())


def _all_nudge_lines():
    out = list(NUDGE_MARKS)
    for lines in NUDGE_SETS.values():
        out.extend(lines)
    return out

def _is_nudge(text):
    """True if `text` is (or contains) a line this proxy injected.

    Checked against BOTH wording sets plus the legacy markers. Missing an entry
    here is what made retries append a second and third nudge instead of
    replacing the first, so the request ended up with three user turns in a row
    all saying the same thing.
    """
    if any(mk in text for mk in NUDGE_MARKS):
        return True
    for lines in NUDGE_SETS.values():
        if any(line in text for line in lines):
            return True
    return False


def force_nudge(body_bytes, level, tool_failed=False, lines=None, tool_lines=None):
    """Guarantee the request carries escalation step `level`, and that it DIFFERS.

    Replaces an existing nudge if there is one; appends a fresh one if there
    is not. Two invariants, both learned from silent failures:

    INVARIANT 1 - the returned body is never byte-identical to the input.
    The caller skips a retry when `new_body == body`, and older code could
    return exactly that: when the body already carried the requested line,
    `replace(x, x)` gave back the same bytes and the retry vanished without a
    log line. So the level is now chosen against what the body already holds.

    INVARIANT 2 - the replace targets a MESSAGE, not a substring. Models quote
    the nudge back inside their own thinking blocks; that quote is part of the
    assistant history and is re-sent on every later turn. A bare substring
    replace could hit the quote and leave the real nudge untouched, so the
    retry went out with the same instruction at the same level - a retry in the
    log, no retry in effect.

    `tool_failed` chooses the wording set (see nudge_for). It only affects the
    text; the splice still replaces whatever line is already there, so a
    text-failure retry that turns into a tool failure swaps one set for the
    other in place rather than stacking a second user turn.
    """
    chosen = tool_lines if tool_failed else lines
    if chosen is None:
        chosen = TOOL_NUDGE_LINES if tool_failed else NUDGE_LINES

    def pick(start):
        """First line at or after `start` that the body does NOT already carry."""
        for lv in range(start, start + len(chosen)):
            cand = nudge_for(lv, tool_failed=tool_failed,
                             lines=lines, tool_lines=tool_lines)
            if not raw_has_message(body_bytes, cand, INJECT_ROLE):
                return cand, False
        # Every line is already in the body. Still return the strongest one:
        # the append below will then add one more message, which changes the
        # body. A duplicate user line is ugly; a skipped retry is a dead turn.
        return nudge_for(start + len(chosen) - 1, tool_failed=tool_failed,
                         lines=lines, tool_lines=tool_lines), True

    # Byte-level first: swap the nudge message we injected earlier. This keeps
    # the rest of the request identical to the first send, which is what lets
    # the retry hit the relay's prompt cache (see the note on raw_append_message).
    if MODE != 'middle':
        text, _ = pick(level)
        for old_text in _all_nudge_lines():
            nb = raw_replace_message(body_bytes, old_text, text, INJECT_ROLE)
            if nb is not None and nb != body_bytes:
                return nb
        nb = raw_append_message(body_bytes, INJECT_ROLE, text)
        if nb is not None and nb != body_bytes:
            return nb

    # Structural fallback (middle placement, or a body the raw splice could not
    # parse). Uses compact separators so the bytes still match what the client
    # sends, rather than json.dumps' default ", " / ": " spacing.
    try:
        req = json.loads(body_bytes)
    except Exception:
        return None
    if not isinstance(req, dict):
        return None
    text, _ = pick(level)
    if MODE == 'middle':
        _inject_middle(req, text)
    else:
        _inject_tail(req, text)
    return json.dumps(req, ensure_ascii=False, separators=(',', ':')).encode()


def strengthen(body_bytes, level):
    """Set the nudge to escalation step `level` (0-based).

    Each level must produce a DIFFERENT body, otherwise a retry is just paying
    to send the same prompt again. Returns new body bytes, or None when no
    nudge could be located (in which case the caller must not retry).
    """
    try:
        req = json.loads(body_bytes)
    except Exception:
        return None
    text = nudge_for(level)
    s = req.get('system')
    if isinstance(s, str):
        if _is_nudge(s):
            req['system'] = text
            return json.dumps(req, ensure_ascii=False).encode()
    elif isinstance(s, list):
        for b in reversed(s):
            if isinstance(b, dict) and b.get('type') == 'text' and _is_nudge(b.get('text') or ''):
                b['text'] = text
                return json.dumps(req, ensure_ascii=False).encode()
    msgs = req.get('messages') or []
    for m in reversed(msgs):
        if not isinstance(m, dict) or m.get('role') not in ('user', 'system'):
            continue
        c = m.get('content')
        if isinstance(c, str) and _is_nudge(c):
            m['content'] = text
            return json.dumps(req, ensure_ascii=False).encode()
        if isinstance(c, list):
            for b in c:
                if isinstance(b, dict) and b.get('type') == 'text' and _is_nudge(b.get('text') or ''):
                    b['text'] = text
                    return json.dumps(req, ensure_ascii=False).encode()
    return None



def _drain(resp):
    """Read a discarded upstream response to the end, but never far.

    Why: a stream that is closed early never emits message_delta, and the relay
    then bills it from message_start, which always carries cache_read=0 - full
    price for a prompt the cache would have covered. Measured on a live relay:
    Y0.0074 for the aborted call against Y0.00021 for the same prompt completed.

    The cost of reading it through is only the output tokens being discarded.
    Measured over 725 blind completions on the same relays: median 78 tokens,
    p75 287, p90 744, p95 1645 - so the typical drain costs about Y0.0006,
    two orders of magnitude below the full-price abort it replaces.

    A cap keeps the tail bounded: responses past DRAIN_MAX_CHARS are cut and
    simply keep the old full-price accounting. The cap counts SSE BYTES, not
    output characters: one streamed delta costs ~180 bytes of JSON envelope
    around every token, so an 8000 cap covered only ~40 tokens and silently
    truncated real answers (a 915-token completion came back client_gone with
    an 8000 cap, and completed cleanly once the cap was raised). 512 KB covers
    roughly p99 of discarded blind completions (7,946 tokens); read-through
    costs about Y0.005 there.
    """
    total = 0
    deadline = time.time() + DRAIN_TIMEOUT
    truncated = False
    try:
        while True:
            if total >= DRAIN_MAX_CHARS or time.time() > deadline:
                truncated = True
                break
            line = resp.readline()
            if not line:
                break
            total += len(line)
    except Exception:
        pass
    finally:
        try:
            resp.close()
        except Exception:
            pass
    return total, truncated

CONNECT_RACE_TIMEOUT = 10.0


def _connect_first(conn, host, ctx=None):
    """Return a no-arg connect() that races every resolved address.

    http.client's own connect() walks getaddrinfo results SEQUENTIALLY with the
    full socket timeout on each, so every attempt that draws a dead address
    sits there until the timeout expires before trying the next one. curl
    races them (happy eyeballs) and stays fast - which is why the same relay
    looks fine in curl and "连接超时" in the proxy.

    One thread per address, first socket that connects wins, the losers are
    closed. CONNECT_RACE_TIMEOUT bounds the whole race, so one blackholed
    address costs at most that once, never a multiplication.
    """
    def connect():
        # conn.host is the host HTTPConnection parsed OUT of the caller's
        # string. The `host` argument may still carry a port ("127.0.0.1:8788"),
        # and passing that to getaddrinfo together with conn.port fails with
        # WSAHOST_NOT_FOUND / gaierror 11001 on every local upstream. Only
        # hostnames without an explicit port hid this bug.
        target_host = conn.host or host
        port = conn.port or (443 if ctx is not None else 80)
        infos = socket.getaddrinfo(target_host, port, 0, socket.SOCK_STREAM)
        # Deterministic order, v4 first: a relay with dual A records should not
        # race the same winner every time by accident of resolver output.
        infos.sort(key=lambda i: (i[0] != socket.AF_INET,))
        errors = []
        got = []
        lock = threading.Lock()
        done = threading.Event()

        def try_one(family, sa):
            s = None
            try:
                s = socket.socket(family, socket.SOCK_STREAM)
                s.settimeout(CONNECT_RACE_TIMEOUT)
                s.connect(sa)
                # The TLS handshake races too, on purpose. A Cloudflare edge
                # that completes the TCP handshake but never answers the
                # ClientHello would otherwise win the race and then hang the
                # turn; wrapping here means "first connection that is actually
                # usable" wins instead.
                if ctx is not None:
                    s = ctx.wrap_socket(s, server_hostname=host)
                    s.settimeout(CONNECT_RACE_TIMEOUT)
                with lock:
                    if got:          # a later winner is a duplicate; drop it
                        try:
                            s.close()
                        except Exception:
                            pass
                        return
                    got.append(s)
                    done.set()
            except Exception as e:
                with lock:
                    errors.append(e)
                if s is not None:
                    try:
                        s.close()
                    except Exception:
                        pass

        threads = [threading.Thread(target=try_one, args=(i[0], i[4]),
                                    daemon=True) for i in infos]
        for t in threads:
            t.start()
        done.wait(CONNECT_RACE_TIMEOUT)
        if not got:
            raise (errors[0] if errors else OSError('no address for %s' % host))
        sock = got[0]
        # A response body can legitimately take minutes; only connect+handshake
        # is bounded above. This restores the body timeout the rest of the file
        # was written against.
        sock.settimeout(600)
        conn.sock = sock
    return connect


class ForwardError(Exception):
    """A failure while opening the upstream request, with the phase it hit.

    `connect` = DNS/TCP/TLS/upload never finished; `headers` = the request went
    out but the relay never sent a status line. Those two are different
    illnesses and used to be logged as one indistinguishable repr.
    """

    def __init__(self, err, phase, elapsed_ms):
        Exception.__init__(self, repr(err))
        self.err = err
        self.phase = phase
        self.elapsed_ms = elapsed_ms


def _mark_first_delta(j, timing, t0):
    """Record when the upstream first produced a non-empty output token.

    `input_json_delta` counts: a tool-only turn has no thinking/text delta at
    all, and the tool JSON is exactly what the client sees first there. Without
    it, every tool turn would be missing the one number this field exists for.
    """
    if timing is None or t0 is None or 'first_delta_ms' in timing:
        return
    if not isinstance(j, dict) or j.get('type') != 'content_block_delta':
        return
    d = j.get('delta') or {}
    if d.get('type') in ('thinking_delta', 'text_delta') \
            and (d.get('thinking') or d.get('text')):
        timing['first_delta_ms'] = int((time.time() - t0) * 1000)
    elif d.get('type') == 'input_json_delta' and d.get('partial_json'):
        timing['first_delta_ms'] = int((time.time() - t0) * 1000)


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    server_version = 'od-think-proxy/1.10'
    upstream = UPSTREAM

    def log_message(self, *args):
        pass

    def _write_chunk(self, data):
        self.wfile.write(f'{len(data):X}\r\n'.encode() + data + b'\r\n')

    # ---------- admin ----------
    def do_GET(self):
        if self.path.startswith('/__admin/mode') or self.path.startswith('/__admin/nudge'):
            from urllib.parse import urlparse, parse_qs
            q = parse_qs(urlparse(self.path).query)
            global MODE, NUDGE_SET, NUDGE_LINES
            if self.path.startswith('/__admin/nudge'):
                if 'set' in q and q['set'] and q['set'][0].strip():
                    want = q['set'][0].strip().upper()
                    if want in NUDGE_SETS:
                        before = NUDGE_SET
                        NUDGE_SET = want
                        NUDGE_LINES = NUDGE_SETS[NUDGE_SET]
                        saved = save_state(nudge_set=NUDGE_SET)
                        log({'t': time.strftime('%Y-%m-%dT%H:%M:%S'),
                             'port': self.server.server_port, 'kind': 'admin_nudge',
                             'from': before, 'to': NUDGE_SET, 'saved': saved,
                             'note': q.get('note', [''])[0]})
                    else:
                        payload = json.dumps({'error': 'unknown nudge set',
                                              'known': list(NUDGE_SETS)}).encode()
                        self.send_response(400)
                        self.send_header('Content-Type', 'application/json')
                        self.send_header('Content-Length', str(len(payload)))
                        self.end_headers()
                        self.wfile.write(payload)
                        self.close_connection = True
                        return
            elif 'set' in q and q['set'] and q['set'][0].strip():
                want = q['set'][0].strip().lower()
                if want in MODES:
                    before = MODE
                    MODE = want
                    # Every switch is logged so a later read of the data can
                    # tell which strategy produced which turn.
                    saved = save_state(mode=MODE)
                    log({'t': time.strftime('%Y-%m-%dT%H:%M:%S'),
                         'port': self.server.server_port, 'kind': 'admin_mode',
                         'from': before, 'to': MODE, 'saved': saved,
                         'note': q.get('note', [''])[0]})
                else:
                    payload = json.dumps({'error': 'unknown mode',
                                          'known': list(MODES)}).encode()
                    self.send_response(400)
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Length', str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    self.close_connection = True
                    return
            payload = json.dumps({'mode': MODE, 'known_modes': list(MODES),
                                  'nudge_set': NUDGE_SET,
                                  'known_nudge_sets': list(NUDGE_SETS),
                                  'nudges': list(NUDGE_LINES),
                                  'inject_role': INJECT_ROLE,
                                  'state_path': STATE_PATH,
                                  'version': self.server_version}).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            self.close_connection = True
            return
        if self.path.startswith('/__admin/upstream'):
            from urllib.parse import urlparse, parse_qs
            q = parse_qs(urlparse(self.path).query)
            if 'set' in q and q['set'] and q['set'][0].strip():
                new = norm_upstream(q['set'][0].strip())
                type(self).upstream = new
                log({'t': time.strftime('%Y-%m-%dT%H:%M:%S'), 'port': self.server.server_port,
                     'kind': 'admin_switch', 'upstream': new})
            else:
                new = self.upstream
            payload = json.dumps({'port': self.server.server_port,
                                  'upstream': new,
                                  'inject_role': INJECT_ROLE,
                                  'inject_target': INJECT_TARGET,
                                  'empty_retry': EMPTY_RETRY,
                                  'empty_min': EMPTY_MIN,
                                  'retry_max_input': EMPTY_RETRY_MAX_INPUT,
                                  'early_release': EARLY_RELEASE,
                                  'abort_text_min': ABORT_TEXT_MIN,
                                  'decide_timeout': DECIDE_TIMEOUT,
                                  'version': self.server_version}).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            self.close_connection = True
            return
        self.send_response(404)
        self.send_header('Content-Length', '0')
        self.end_headers()
        self.close_connection = True

    # ---------- forwarding ----------
    def _forward(self, body, fwd, up):
        """Open a request upstream. Returns (conn, resp).

        Also fills self._up_timing with the two halves every timeout complaint
        needs separated: how long the socket/DNS/TLS/upload took, and how long
        the relay then sat on it before producing a status line.
        Raises ForwardError so the caller can log which half failed.
        """
        t_conn = time.time()
        if up.startswith('http:'):
            host = up[len('http:'):].lstrip('/')
            conn = http.client.HTTPConnection(host, timeout=600)
            conn.connect = _connect_first(conn, host)
        else:
            host = up[len('https:'):].lstrip('/')
            ctx = ssl.create_default_context()
            conn = http.client.HTTPSConnection(host, timeout=600, context=ctx)
            conn.connect = _connect_first(conn, host, ctx)
        h = dict(fwd)
        h['content-length'] = str(len(body))
        try:
            conn.request('POST', self.path, body=body, headers=h)
        except Exception as e:
            raise ForwardError(e, 'connect', int((time.time() - t_conn) * 1000))
        t_sent = time.time()
        self._up_timing = {
            'send_ms': int((t_sent - t_conn) * 1000),
        }
        try:
            resp = conn.getresponse()
        except Exception as e:
            self._up_timing['headers_ms'] = int((time.time() - t_sent) * 1000)
            raise ForwardError(e, 'headers', int((time.time() - t_conn) * 1000))
        self._up_timing['headers_ms'] = int((time.time() - t_sent) * 1000)
        return conn, resp

    def _send_error(self, e, up):
        # Unwrap ForwardError before it reaches the client or the log text:
        # `ForwardError("ConnectionRefusedError(...)")` reads as a proxy bug
        # rather than as what the upstream did.
        inner = e.err if isinstance(e, ForwardError) else e
        payload = json.dumps({'type': 'error',
                              'error': {'type': 'proxy_error', 'message': repr(inner)}}).encode()
        self.send_response(599)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)
        self.close_connection = True
        rec = {'t': time.strftime('%Y-%m-%dT%H:%M:%S'), 'port': self.server.server_port,
               'upstream': up, 'kind': 'connect_error', 'err': repr(inner)[:200]}
        # Which half failed, and when. Without the phase, a reset during the
        # TLS/upload and a reset after a 200-line never came are the same line.
        if isinstance(e, ForwardError):
            rec['phase'] = e.phase
            rec['phase_ms'] = e.elapsed_ms
            rec['ms'] = e.elapsed_ms
        log(rec)

    def _send_buffered_json(self, status, headers, data, injected, retried, up, t0,
                            stats, ab_arm=None, timing=None):
        self.send_response(status)
        for k, v in headers:
            if k.lower() in ('transfer-encoding', 'content-length', 'connection'):
                continue
            self.send_header(k, v)
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)
        self.close_connection = True
        rec = {'t': time.strftime('%Y-%m-%dT%H:%M:%S'), 'port': self.server.server_port,
               'upstream': up, 'path': self.path, 'status': status,
               'kind': 'nonstream', 'injected': injected, 'retried': retried,
               'ms': int((time.time() - t0) * 1000)}
        if ab_arm:
            rec['ab_arm'] = ab_arm
        if timing:
            rec['timing'] = timing
        rec.update(stats)
        log(rec)

    def _json_thinking_chars(self, data):
        try:
            j = json.loads(data)
        except Exception:
            return None, None
        chars = 0
        rt = _usage_reasoning_tokens(j.get('usage'))
        for b in j.get('content') or []:
            if isinstance(b, dict) and b.get('type') == 'thinking':
                chars += len(b.get('thinking') or '')
        return chars, rt

    def _json_has_tool(self, data):
        """Whether a non-streaming body contains a tool_use block.

        The streaming path already classifies this as `no_thinking_tool`; the
        buffered JSON path had no equivalent, so a blind tool call over a
        non-SSE response was retried with the prose wording. Kept separate
        from _json_thinking_chars so the existing return shape stays intact.
        """
        try:
            j = json.loads(data)
        except Exception:
            return False
        for b in j.get('content') or []:
            if isinstance(b, dict) and b.get('type') == 'tool_use':
                return True
        return False

    def do_POST(self):
        try:
            n = int(self.headers.get('content-length', 0) or 0)
        except ValueError:
            n = 0
        body = self.rfile.read(n)
        try:
            req = json.loads(body)
        except Exception:
            req = None

        # Per-session attribution. Claude Code sends this header on every
        # request; keeping it in the log is what makes "which session was this
        # turn?" answerable without guessing from timestamps.
        sess = (self.headers.get('X-Claude-Code-Session-Id') or '').strip()[:36]

        # Per-request A/B arm. Chosen once here and carried through the whole
        # turn, including every retry, so an arm swap mid-turn cannot happen.
        ab_arm, ab_lines = ab_pick()
        # The arm only affects TOOL-failure turns. A prose failure keeps the
        # process default (B): C is worded to gate a tool call, and applying
        # it to a blind-prose turn would be an off-topic instruction. Keeping
        # the prose arm fixed is also what makes the comparison clean - the
        # only thing differing between arms is the line a tool turn receives.
        req_lines = None
        req_tool_lines = ab_lines if ab_arm else None
        # First-send injection (mode=first/middle) stays on the process
        # default for the same reason; in the default retry mode it is unused.
        req_reflect = None

        injected = False
        summary = False
        n_msgs = len(req.get('messages') or []) if isinstance(req, dict) else None
        summary_tail = None
        if isinstance(req, dict):
            try:
                summary = is_summary_request(req)
                if summary:
                    # Kept so the log can prove WHY a turn was exempted. Without
                    # this there is no way to tell a real summary turn from a
                    # false positive after the fact.
                    summary_tail = _last_user_text(req)[:120]
                injected = maybe_inject_reflection(req, text=req_reflect)
            except Exception:
                injected = False
            if injected:
                # Splice into the raw bytes, never re-serialise: json.dumps
                # rewrites the whole body (30,197 bytes of pure whitespace on a
                # measured 3.1 MB request) and a prefix that differs by one byte
                # misses the relay's prompt cache.
                if MODE == 'middle':
                    body = json.dumps(req, ensure_ascii=False,
                                      separators=(',', ':')).encode()
                else:
                    nb = raw_append_message(body, INJECT_ROLE,
                                            req_reflect or REFLECT_TEXT)
                    if nb is not None:
                        body = nb
                    else:
                        body = json.dumps(req, ensure_ascii=False,
                                          separators=(',', ':')).encode()

        fwd = {k: v for k, v in self.headers.items()
               if k.lower() not in ('host', 'content-length', 'connection',
                                    'accept-encoding', 'transfer-encoding')}
        if not any(k.lower() == 'user-agent' for k in fwd):
            fwd['user-agent'] = 'claude-cli/2.1.303 (external, cli)'

        up = self.upstream
        t0 = time.time()
        attempts = 0
        # Latency breakdown for THIS attempt, from _forward. send_ms/headers_ms
        # are what separates "could not reach the relay" from "relay took the
        # request and went quiet" - the two complaints that read identically in
        # the transcript as "连接超时".
        self._up_timing = {}
        # Which wording set the retries used, carried ACROSS attempts: each
        # attempt builds a fresh stats dict, so recording it in stats alone
        # loses it the moment a retry succeeds (the successful attempt's stats
        # replace the failing one's, and with them the evidence of what was
        # sent to get there).
        wording_used = None
        while True:
            # Per-attempt baseline. A retried turn must report the latency of
            # the attempt the client actually received, not that plus the
            # discarded first one; `attempt_start_ms` keeps the link back to
            # the turn's own clock.
            t_att = time.time()
            try:
                conn, resp = self._forward(body, fwd, up)
            except Exception as e:
                self._send_error(e, up)
                return
            timing = dict(self._up_timing or {})
            timing['attempt'] = attempts
            timing['attempt_start_ms'] = int((t_att - t0) * 1000)
            timing['first_line_ms'] = int((time.time() - t_att) * 1000)

            ctype = resp.getheader('content-type', '')
            if 'text/event-stream' not in ctype:
                data = resp.read()
                try:
                    conn.close()
                except Exception:
                    pass
                timing['body_ms'] = int((time.time() - t_att) * 1000)
                stats = {}
                chars, rt = self._json_thinking_chars(data)
                stats['thinking_chars'] = chars
                stats['reasoning_tokens'] = rt
                empty = (chars is not None and chars <= THINK_MIN
                         and (rt is None or rt <= 2))
                # Same rule as the streaming path: judge every response, and
                # retry with a genuinely different prompt while the bound
                # allows it. A summary turn is exempt from the retry.
                # A blind tool call gets the tool wording and the shorter
                # retry budget, exactly like the SSE path's no_thinking_tool.
                js_tool = self._json_has_tool(data) if empty else False
                if empty and js_tool:
                    stats['decided_by'] = 'no_thinking_tool'
                js_budget = min(EMPTY_RETRIES, TOOL_RETRY_MAX) if js_tool \
                    else EMPTY_RETRIES
                if empty and summary:
                    stats['summary_turn'] = True
                    stats['retry_skipped'] = 'summary'
                elif empty and EMPTY_RETRY and resp.status == 200 \
                        and attempts < js_budget and _retry_allowed(req):
                    wording_used = 'C' if js_tool else 'B'
                    new_body = force_nudge(body, attempts + 1,
                                           tool_failed=js_tool,
                                           lines=req_lines,
                                           tool_lines=req_tool_lines)
                    if new_body and new_body != body:
                        attempts += 1
                        body = new_body
                        continue
                    stats['retry_skipped'] = ('no_nudge' if new_body is None
                                              else 'identical_body')
                elif empty:
                    if not EMPTY_RETRY:
                        stats['retry_skipped'] = 'disabled'
                    elif attempts >= js_budget:
                        stats['retry_skipped'] = 'exhausted'
                    elif resp.status != 200:
                        stats['retry_skipped'] = 'status_%s' % resp.status
                    elif not _retry_allowed(req):
                        stats['retry_skipped'] = 'size_gate'
                    else:
                        stats['retry_skipped'] = 'unknown'
                if wording_used:
                    stats['retry_wording'] = wording_used
                self._send_buffered_json(resp.status, resp.getheaders(), data,
                                         injected, attempts > 0, up, t0, stats,
                                         ab_arm=ab_arm, timing=timing)
                return

            # ---- SSE ----
            # EVERY response is judged, injected or not. The old code streamed
            # un-injected turns straight through (`_stream_plain`) and logged
            # them as by=None - 279 of those in one session, none of them ever
            # checked for reasoning at all. An un-injected turn is exactly the
            # one most likely to come back blind, so it needs the check most.
            allow_abort = (ABORT_MAX_INPUT <= 0
                           or _rough_input_tokens(req) <= ABORT_MAX_INPUT)
            # Whether this request offers tools at all decides whether a text
            # preamble may be a tool turn in disguise - see _read_until_decided.
            expect_tool = bool(isinstance(req, dict) and req.get('tools'))
            buffered, stats, decided, reason = self._read_until_decided(
                resp, allow_abort, expect_tool, timing=timing, t0=t_att)
            stats['decided_by'] = reason
            if summary_tail:
                stats['summary_tail'] = summary_tail

            # The single rule: a turn is acceptable only once it has produced
            # more than THINK_MIN characters of reasoning. Everything else is
            # blind output and gets thrown away.
            #
            # Retry is bounded twice over, on purpose:
            #   - attempts < EMPTY_RETRIES, the hard circuit breaker
            #   - _retry_allowed(), which refuses to re-send a prompt big
            #     enough that a second pass is real money. acting_without_
            #     thinking used to bypass this, and the capture shows one
            #     615k-token prompt sent 5 times as a result.
            thought = stats['thinking_chars'] > THINK_MIN
            blind = not thought
            # A tool call with no reasoning gets the tool wording and budget.
            #
            # "Tool turn" is decided by what the model DID, not by which abort
            # fired first. The old test was `reason == 'no_thinking_tool'`,
            # which misses the common shape "one sentence of prose, then a
            # tool call": its text crosses the 20-char threshold before the
            # tool_use block opens, so it aborted as no_thinking_answering and
            # was retried with B. B describes where reasoning belongs in the
            # OUTPUT, which a tool call satisfies vacuously - it cannot gate
            # the call. Any observed tool_use means this is a tool turn and
            # must get C.
            tool_turn = (reason == 'no_thinking_tool'
                         or stats.get('tool_uses', 0) > 0)
            # Budget: tool turns are capped by TOOL_RETRY_MAX. Over the full
            # B sample: in the 700+ message band ALL 344 failed retries were
            # tool calls, and 12 of 61 long-context 2nd retries still recovered
            # (19.7%). Raised to 2.
            budget = EMPTY_RETRIES
            if tool_turn:
                budget = min(EMPTY_RETRIES, TOOL_RETRY_MAX)
            allowed = (EMPTY_RETRY and blind and attempts < budget
                       and _retry_allowed(req))

            # Every rejection is recorded. A blind turn that was not retried
            # used to leave no trace at all, so 1596 of them (56% of all blind
            # turns, median 244k input tokens) looked identical to turns that
            # were simply never blind. The rate could not be measured and the
            # silent branches could not be found.
            if blind and not allowed:
                if summary:
                    # The one exemption, and only from the retry: a summary
                    # turn is answering exactly as instructed, so re-sending
                    # the whole conversation to demand reasoning would be
                    # pure waste.
                    stats['summary_turn'] = True
                    stats['retry_skipped'] = 'summary'
                elif not EMPTY_RETRY:
                    stats['retry_skipped'] = 'disabled'
                elif attempts >= budget:
                    stats['retry_skipped'] = 'exhausted'
                elif not _retry_allowed(req):
                    stats['retry_skipped'] = 'size_gate'
                else:
                    stats['retry_skipped'] = 'unknown'
            if allowed:
                # attempts+1: retry N must be one step ABOVE what the body
                # already carries. Level 0 is the default injection, so asking
                # for level `attempts` would rebuild the identical body on the
                # first retry and the `new_body != body` guard would silently
                # skip it - which is exactly what happened when the default was
                # raised to the level-0 wording.
                tool_failed = tool_turn
                # Record which wording actually went out. Without this the
                # log cannot separate a B retry from a C retry after the fact,
                # so an unexplained change in recovery rate cannot be traced
                # to the wording that produced it.
                wording_used = 'C' if tool_failed else 'B'
                new_body = force_nudge(body, attempts + 1,
                                       tool_failed=tool_failed,
                                       lines=req_lines,
                                       tool_lines=req_tool_lines)
                if new_body and new_body != body:
                    # Drain, do not cut. Measured on a live relay:
                    # a stream that is closed early never reaches message_delta,
                    # and the relay then bills it from message_start, which
                    # always reports cache_read=0 - full price for a prompt the
                    # cache would have covered (Y0.0074 vs Y0.00021, 35x).
                    # Reading the discarded response to the end in the
                    # background makes the relay finalise usage correctly, and
                    # the retry is issued at once so nothing waits on it.
                    threading.Thread(target=_drain, args=(resp,),
                                     daemon=True).start()
                    attempts += 1
                    body = new_body
                    continue
                # force_nudge now guarantees a different body, so reaching here
                # means the request could not be spliced at all (unparsable
                # body, or a shape neither the byte path nor the structural
                # path recognises). Record it as a skip with its reason so the
                # turn is visible in the data instead of silently passing.
                stats['retry_skipped'] = ('no_nudge' if new_body is None
                                          else 'identical_body')

            if wording_used:
                stats['retry_wording'] = wording_used
            self._stream_buffered(buffered, resp, up, t0, stats, injected,
                                  attempts > 0, decided, n_msgs, attempts, sess,
                                  ab_arm=ab_arm, timing=timing)
            return

    def _read_until_decided(self, resp, allow_abort=True, expect_tool=False,
                            timing=None, t0=None):
        # returns (buffered, stats, decided, reason)
        """Read SSE until the turn can be judged, and say which way.

        The state machine has exactly one acceptance condition and three ways
        to reject:

          thinking_chars > THINK_MIN        -> thinking_ok           (accept)
          a tool_use block has opened       -> no_thinking_tool       (reject)
          text_chars >= ABORT_TEXT_MIN      -> no_thinking_answering  (reject)
          message_stop                      -> complete / answering  (reject)

        `thinking_ok` is checked first and wins outright.

        The rejects are early on purpose: a few blind turns are enough to
        wreck a long session, so the proxy would rather cut a turn short than
        let a blind one through. That trade is safe because output order is
        fixed - reasoning comes first, the answer or the tool call comes
        after. A model that emits an answer and then reasons about it does not
        exist, so there is no healthy turn for these rules to cut.

        `expect_tool` defers the TEXT-based reject when the request declares
        tools. Reason: the common failure shape in agent work is one sentence
        of preamble ("好的，我先看一下") followed by a tool call. The preamble
        crosses ABORT_TEXT_MIN before the tool_use block opens, so judging on
        text alone classified that turn as a PROSE failure and retried it with
        the prose wording - which says where reasoning belongs in the output
        and therefore cannot gate a call. Waiting for the tool block (or for
        message_stop, capped at LONG_TEXT_OK characters so a genuinely long
        blind answer is not held to its last token) classifies it correctly and
        lets the retry carry the tool wording. The wait is nearly free in cost:
        the discarded response
        is drained to the end anyway (see _drain), so the only difference is
        that the retry starts a little later.

        If the upstream stalls without finishing, stop waiting after
        DECIDE_TIMEOUT seconds and pass the buffered content through
        unjudged. A slow upstream must not become a lost response.
        """
        stats = {'blocks': [], 'thinking_chars': 0, 'text_chars': 0,
                 'rewritten': 0, 'reasoning_tokens': None, 'tool_uses': 0}
        buffered = []
        decided = False
        reason = "eof"
        deadline = time.time() + DECIDE_TIMEOUT
        while True:
            if DECIDE_TIMEOUT > 0 and time.time() > deadline:
                stats['timed_out'] = True
                break
            line = resp.readline()
            raw_dump(self.server.server_port, line.decode('utf-8', 'replace').rstrip())
            if not line:
                break
            out = line
            if line.startswith(b'data:'):
                raw = line[5:].strip()
                if raw and raw != b'[DONE]':
                    try:
                        j = json.loads(raw)
                    except Exception:
                        j = None
                    if isinstance(j, dict):
                        sse_stats(j, stats)
                        _mark_first_delta(j, timing, t0)
                        if rewrite(j):
                            stats['rewritten'] += 1
                            out = b'data: ' + json.dumps(
                                j, ensure_ascii=False).encode() + b'\n'
                        t = j.get('type')
                        # Acceptance first: the moment the turn has provably
                        # reasoned, release it so a healthy turn streams at
                        # full speed. Everything below this line is a reject.
                        if stats['thinking_chars'] > THINK_MIN:
                            decided = True
                            reason = "thinking_ok"
                        elif allow_abort and stats.get('tool_uses', 0) > 0:
                            # A tool call with no reasoning is the same failure
                            # as an answer with no reasoning - the model acted
                            # blind. Checked BEFORE the text reject so a
                            # preamble-plus-call turn is classified as what it
                            # is: a tool turn. Nothing was written to discard,
                            # so aborting costs only the prompt (a cache hit).
                            decided = True
                            reason = "no_thinking_tool"
                        elif (allow_abort and ABORT_TEXT_MIN > 0
                              and (not expect_tool
                                   or stats['text_chars'] >= LONG_TEXT_OK)
                              and stats['text_chars'] >= ABORT_TEXT_MIN):
                            # No thinking yet AND the model is already emitting
                            # its answer. That pair locks it down: it is
                            # answering without reasoning, not merely slow.
                            #
                            # With tools declared, the same bytes may be a
                            # preamble to a call, so the wait is extended -
                            # but only up to LONG_TEXT_OK, not forever. A
                            # 2000-char answer with no call is prose, and
                            # holding it to its last token just to classify it
                            # would multiply the client's wait on every long
                            # blind answer.
                            decided = True
                            reason = "no_thinking_answering"
                        elif t == 'message_stop':
                            # End of a response with no reasoning. If it wrote
                            # anything, that is blind prose and gets the prose
                            # retry; an empty response is just complete.
                            decided = True
                            reason = ("no_thinking_answering"
                                      if stats['text_chars'] > 0 else "complete")
            buffered.append(out)
            if decided:
                break
        return buffered, stats, decided, reason

    def _stream_buffered(self, buffered, resp, up, t0, stats, injected, retried,
                         decided, n_msgs=None, attempts=None, sess='', ab_arm=None,
                         timing=None):
        self.send_response(resp.status)
        for k, v in resp.getheaders():
            if k.lower() in ('transfer-encoding', 'content-length', 'connection'):
                continue
            self.send_header(k, v)
        self.send_header('Transfer-Encoding', 'chunked')
        self.end_headers()
        # Did the CLIENT hang up mid-stream? That is what ESC does: Claude Code
        # closes the connection, and the proxy must NOT mirror that close onto
        # the upstream. An aborted stream gets billed quota with cache=0 and
        # end_reason=client_gone - full price for a prompt whose cache entry
        # was perfectly fine.
        # So on a client disconnect, keep reading upstream in the background
        # (same as the retry path's _drain) and let the relay finalise usage.
        client_gone = False
        if timing is not None and buffered:
            # When the client sees its first byte, measured from this attempt's
            # own start. Always >= first_line_ms because the proxy buffers
            # until it can judge the turn; the gap IS the proxy's added latency.
            timing['client_first_ms'] = int(
                (time.time() - t0 - (timing.get('attempt_start_ms', 0) / 1000.0))
                * 1000)
        try:
            for out in buffered:
                self._write_chunk(out)
            if decided:
                while True:
                    line = resp.readline()
                    raw_dump(self.server.server_port, line.decode('utf-8', 'replace').rstrip())
                    if not line:
                        break
                    out = line
                    if line.startswith(b'data:'):
                        raw = line[5:].strip()
                        if raw and raw != b'[DONE]':
                            try:
                                j = json.loads(raw)
                            except Exception:
                                j = None
                            if isinstance(j, dict):
                                sse_stats(j, stats)
                                _mark_first_delta(j, timing, t0)
                                if rewrite(j):
                                    stats['rewritten'] += 1
                                    out = b'data: ' + json.dumps(
                                        j, ensure_ascii=False).encode() + b'\n'
                    self._write_chunk(out)
            self.wfile.write(b'0\r\n\r\n')
        except (BrokenPipeError, ConnectionResetError):
            client_gone = True
        finally:
            self.close_connection = True
        if client_gone:
            # The socket to the client is dead but `resp` is still live. Read it
            # to message_stop in the background so the relay settles the usage
            # as done-with-cache instead of client_gone-at-full-price.
            stats['client_gone'] = True
            threading.Thread(target=_drain, args=(resp,),
                             daemon=True).start()
            rec = {'t': time.strftime('%Y-%m-%dT%H:%M:%S'), 'port': self.server.server_port,
                   'upstream': up, 'path': self.path, 'status': resp.status, 'kind': 'sse',
                   'injected': injected, 'retried': retried, 'messages': n_msgs,
                   'attempts': attempts, 'mode': MODE, 'nudge_set': NUDGE_SET, 'sess': sess,
                   'ms': int((time.time() - t0) * 1000), 'stats': stats}
            if timing:
                rec['timing'] = timing
            if ab_arm:
                rec['ab_arm'] = ab_arm
            log(rec)
            return
        rec = {'t': time.strftime('%Y-%m-%dT%H:%M:%S'), 'port': self.server.server_port,
               'upstream': up, 'path': self.path, 'status': resp.status, 'kind': 'sse',
               'injected': injected, 'retried': retried, 'messages': n_msgs,
               'attempts': attempts, 'mode': MODE, 'nudge_set': NUDGE_SET, 'sess': sess,
               'ms': int((time.time() - t0) * 1000), 'stats': stats}
        if timing:
            rec['timing'] = timing
        if ab_arm:
            rec['ab_arm'] = ab_arm
        log(rec)


def make_server(port, upstream):
    h = type('BoundHandler', (Handler,), {'upstream': upstream})
    srv = http.server.ThreadingHTTPServer(('127.0.0.1', port), h)
    srv.daemon_threads = True
    return srv


def main():
    routes = parse_routes(os.environ.get('OD_PROXY_ROUTES', ''))
    if not routes:
        routes = [(PORT, norm_upstream(UPSTREAM))]
    servers = []
    for port, upstream in routes:
        srv = make_server(port, upstream)
        servers.append(srv)
        print(f'od-think-proxy listening on 127.0.0.1:{port} -> {upstream} '
              f'(reflect={"on" if REFLECT_TEXT else "off"}, '
              f'role={INJECT_ROLE}, empty_retry={EMPTY_RETRY}/{EMPTY_RETRIES})', flush=True)
    for srv in servers[1:]:
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        servers[0].serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        for srv in servers:
            try:
                srv.server_close()
            except Exception:
                pass


if __name__ == '__main__':
    main()
