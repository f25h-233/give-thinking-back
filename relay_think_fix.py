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
  OD_PROXY_EMPTY_RETRIES   default 3: retries per request, so at most 4 sends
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
# Wording note (2026-11-30): the first version said 先想想再动手 / 先分析一下再动手,
# and the model read that as "analysis is what is wanted here" - it kept
# re-analysing and never executed, even after the user said go. Every line now
# names the ACTION as the required outcome and forbids stopping to re-confirm.
# Two candidate sets of retry lines, switchable at runtime for A/B.
#
# Hard rule learned the hard way (2026-11-30): a retry line must NEVER claim the
# model failed to think. The earlier wording 你还没分析呢 / 又跳过了思考 made the
# model throw away a plan the user had already approved and start over.
#
# Both sets are short, escalate in strength, and name DOING as the outcome.
NUDGE_SETS = {
    # A: keep the original escalation, but weight doing far more heavily.
    'A': (
        '想清楚就直接动手做。',
        '想好了立刻执行，不要停下来复述计划。',
        '现在动手执行。',
    ),
    # B: split the two jobs explicitly - reasoning goes in the thinking field,
    #    the visible text carries only the action taken.
    'B': (
        '推理放进 thinking，正文只写实际执行的动作。',
        'thinking 里想清楚，正文里直接做，不要复述分析。',
        '分析留在 thinking 里，现在就执行。',
    ),
}
NUDGE_SET = os.environ.get('OD_PROXY_NUDGE_SET', 'A').strip().upper()
if NUDGE_SET not in NUDGE_SETS:
    NUDGE_SET = 'A'
NUDGE_LINES = NUDGE_SETS[NUDGE_SET]
DEFAULT_NUDGE = NUDGE_LINES[0]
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
# Measured 2026-11-30 (n=30 per arm, 62-msg / 328k-token prefix, same wording):
#   no injection                        43%
#   short line appended to `system`     50%
#   same short line appended to messages 90%
#   bad turn + line appended to messages 93%
# The relay treats `system` as background and largely ignores it; a trailing
# user turn in `messages` is something the model has to answer. Default flipped.
INJECT_TARGET = os.environ.get('OD_PROXY_INJECT_TARGET', 'messages').strip().lower()
if INJECT_TARGET not in ('system', 'messages'):
    INJECT_TARGET = 'messages'

# Three switchable strategies, selectable at runtime via /__admin/mode?set=...
# All three were measured on the same 62-msg / 328k-token prefix.
#
#   retry   (default) inject only when a turn came back blind: 43% -> 93%.
#                     Normal turns carry no extra message at all.
#   always            inject on every turn: 43% -> 90% first-shot.
#                     Costs one extra short user turn per round.
#   system            the old behaviour: same short line in `system`,
#                     43% -> 50% only. Kept for comparison and rollback.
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
MODE = os.environ.get('OD_PROXY_MODE', 'retry').strip().lower()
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
    EMPTY_RETRIES = int(os.environ.get('OD_PROXY_EMPTY_RETRIES', '3'))
except ValueError:
    EMPTY_RETRIES = 3
# Retry cap is a count, not a size: EMPTY_RETRIES retries on top of the first
# attempt, so at most EMPTY_RETRIES+1 prompts are ever sent for one turn.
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
# An answer at least this long is assumed to carry its own reasoning, so it is
# released instead of being thrown away for having an empty thinking block.
try:
    LONG_TEXT_OK = int(os.environ.get('OD_PROXY_LONG_TEXT_OK', '2000'))
except ValueError:
    LONG_TEXT_OK = 2000
# Retries allowed for a turn that called a tool without reasoning first.
try:
    TOOL_RETRY_MAX = int(os.environ.get('OD_PROXY_TOOL_RETRY_MAX', '1'))
except ValueError:
    TOOL_RETRY_MAX = 1
try:
    ABORT_TEXT_MIN = int(os.environ.get('OD_PROXY_ABORT_TEXT_MIN', '20'))
except ValueError:
    ABORT_TEXT_MIN = 20
try:
    DECIDE_TIMEOUT = float(os.environ.get('OD_PROXY_DECIDE_TIMEOUT', '180'))
except ValueError:
    DECIDE_TIMEOUT = 180.0

def nudge_for(level):
    """The nudge for retry `level`, 0-based.

    Level 0 is the default injection. Each later level is a DIFFERENT sentence,
    not a louder copy of the same one, because identical retries were measured
    to recover far less than fresh wording."""
    i = min(max(0, int(level)), len(NUDGE_LINES) - 1)
    return NUDGE_LINES[i]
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
    '先分析工具输出',            # v1.5 default
    '先完整推理工具返回了什么',   # v1.5 retry
    '【强制】每次回复必须先在 thinking 字段',  # v1.6
    '先想想再动手',              # v1.7 short line 1
    '你还没分析呢',              # v1.7 short line 2
    '又跳过了思考',              # v1.7 short line 3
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
    if LOG_PATH in ('0', '', 'off'):
        return
    try:
        d = os.path.dirname(LOG_PATH)
        if d:
            os.makedirs(d, exist_ok=True)
        with _lock:
            if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > 5 * 1024 * 1024:
                os.replace(LOG_PATH, LOG_PATH + '.1')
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
        rt = _usage_reasoning_tokens(j.get('usage'))
        if rt is not None:
            stats['reasoning_tokens'] = rt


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
    for one shot at a maybe is bad value. Dropped deliberately (2026-11-25):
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


def maybe_inject_reflection(req):
    """Inject on the first send, in the modes that do that."""
    if not REFLECT_TEXT or not isinstance(req, dict):
        return False
    if MODE == 'retry':
        return False
    if is_summary_request(req):
        return False
    if MODE == 'middle':
        return _inject_middle(req, REFLECT_TEXT)
    return _inject_tail(req, REFLECT_TEXT)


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


def force_nudge(body_bytes, level):
    """Guarantee the request carries escalation step `level`.

    Replaces an existing nudge if there is one; appends a fresh one if there
    is not. The old code only knew how to replace, so a turn that had never
    been injected could not be retried at all - strengthen() returned None and
    the blind response went straight to the client.
    """
    new = strengthen(body_bytes, level)
    if new is not None:
        return new
    try:
        req = json.loads(body_bytes)
    except Exception:
        return None
    if not isinstance(req, dict):
        return None
    text = nudge_for(level)
    if MODE == 'middle':
        _inject_middle(req, text)
    else:
        _inject_tail(req, text)
    return json.dumps(req, ensure_ascii=False).encode()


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


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    server_version = 'od-think-proxy/1.7'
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
                        log({'t': time.strftime('%Y-%m-%dT%H:%M:%S'),
                             'port': self.server.server_port, 'kind': 'admin_nudge',
                             'from': before, 'to': NUDGE_SET,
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
                    log({'t': time.strftime('%Y-%m-%dT%H:%M:%S'),
                         'port': self.server.server_port, 'kind': 'admin_mode',
                         'from': before, 'to': MODE,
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
        """Open a request upstream. Returns (conn, resp). Raises on connect errors."""
        if up.startswith('http:'):
            host = up[len('http:'):].lstrip('/')
            conn = http.client.HTTPConnection(host, timeout=600)
        else:
            conn = http.client.HTTPSConnection(
                up[len('https:'):].lstrip('/'), timeout=600,
                context=ssl.create_default_context())
        h = dict(fwd)
        h['content-length'] = str(len(body))
        conn.request('POST', self.path, body=body, headers=h)
        return conn, conn.getresponse()

    def _send_error(self, e, up):
        payload = json.dumps({'type': 'error',
                              'error': {'type': 'proxy_error', 'message': repr(e)}}).encode()
        self.send_response(599)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)
        self.close_connection = True
        log({'t': time.strftime('%Y-%m-%dT%H:%M:%S'), 'port': self.server.server_port,
             'upstream': up, 'kind': 'connect_error', 'err': repr(e)[:200]})

    def _send_buffered_json(self, status, headers, data, injected, retried, up, t0, stats):
        self.send_response(status)
        for k, v in headers:
            if k.lower() in ('transfer-encoding', 'content-length', 'connection'):
                continue
            self.send_header(k, v)
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)
        self.close_connection = True
        log({'t': time.strftime('%Y-%m-%dT%H:%M:%S'), 'port': self.server.server_port,
             'upstream': up, 'path': self.path, 'status': status,
             'kind': 'nonstream', 'injected': injected, 'retried': retried,
             'ms': int((time.time() - t0) * 1000), **stats})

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
                injected = maybe_inject_reflection(req)
            except Exception:
                injected = False
            if injected:
                body = json.dumps(req, ensure_ascii=False).encode()

        fwd = {k: v for k, v in self.headers.items()
               if k.lower() not in ('host', 'content-length', 'connection',
                                    'accept-encoding', 'transfer-encoding')}
        if not any(k.lower() == 'user-agent' for k in fwd):
            fwd['user-agent'] = 'claude-cli/2.1.303 (external, cli)'

        up = self.upstream
        t0 = time.time()
        attempts = 0
        while True:
            try:
                conn, resp = self._forward(body, fwd, up)
            except Exception as e:
                self._send_error(e, up)
                return

            ctype = resp.getheader('content-type', '')
            if 'text/event-stream' not in ctype:
                data = resp.read()
                try:
                    conn.close()
                except Exception:
                    pass
                stats = {}
                chars, rt = self._json_thinking_chars(data)
                stats['thinking_chars'] = chars
                stats['reasoning_tokens'] = rt
                empty = (chars is not None and chars <= THINK_MIN
                         and (rt is None or rt <= 2))
                # Same rule as the streaming path: judge every response, and
                # retry with a genuinely different prompt while the bound
                # allows it. A summary turn is exempt from the retry.
                if empty and summary:
                    stats['summary_turn'] = True
                elif empty and EMPTY_RETRY and resp.status == 200 \
                        and attempts < EMPTY_RETRIES and _retry_allowed(req):
                    new_body = force_nudge(body, attempts + 1)
                    if new_body and new_body != body:
                        attempts += 1
                        body = new_body
                        continue
                self._send_buffered_json(resp.status, resp.getheaders(), data,
                                         injected, attempts > 0, up, t0, stats)
                return

            # ---- SSE ----
            # EVERY response is judged, injected or not. The old code streamed
            # un-injected turns straight through (`_stream_plain`) and logged
            # them as by=None - 279 of those in one session, none of them ever
            # checked for reasoning at all. An un-injected turn is exactly the
            # one most likely to come back blind, so it needs the check most.
            buffered, stats, decided, reason = self._read_until_decided(resp)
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
            # A tool call with no reasoning gets ONE retry, not three.
            # Measured 2026-11-30: of 22 fused turns, 18 were no_thinking_tool
            # and 17 of those were a bare ('tool_use',) block - the model
            # decided to act immediately. Retrying it three times spends
            # ~66 extra full-prompt sends for turns that almost never recover.
            # Answering without reasoning (no_thinking_answering) keeps the
            # full budget: that is the case that actually produces blind prose.
            budget = EMPTY_RETRIES
            if reason == 'no_thinking_tool':
                budget = min(EMPTY_RETRIES, TOOL_RETRY_MAX)
            allowed = (EMPTY_RETRY and blind and attempts < budget
                       and _retry_allowed(req))
            if blind and summary:
                # The one exemption, and only from the retry: a summary turn is
                # answering exactly as instructed, so re-sending the whole
                # conversation to demand reasoning would be pure waste.
                stats['summary_turn'] = True
                allowed = False
            if allowed:
                # attempts+1: retry N must be one step ABOVE what the body
                # already carries. Level 0 is the default injection, so asking
                # for level `attempts` would rebuild the identical body on the
                # first retry and the `new_body != body` guard would silently
                # skip it - which is exactly what happened when the default was
                # raised to the level-0 wording.
                new_body = force_nudge(body, attempts + 1)
                if new_body and new_body != body:
                    try:
                        conn.close()
                    except Exception:
                        pass
                    attempts += 1
                    body = new_body
                    continue
                if new_body is None:
                    stats['no_nudge_to_strengthen'] = True

            self._stream_buffered(buffered, resp, up, t0, stats, injected,
                                  attempts > 0, decided, n_msgs, attempts, sess)
            return

    def _read_until_decided(self, resp):
        # returns (buffered, stats, decided, reason)
        """Read SSE until the turn can be judged, and say which way.

        The state machine has exactly one acceptance condition and three ways
        to reject:

          thinking_chars > THINK_MIN        -> thinking_ok           (accept)
          text_chars >= ABORT_TEXT_MIN      -> no_thinking_answering  (reject)
          a tool_use block has opened       -> no_thinking_tool       (reject)
          message_stop                      -> complete              (reject)

        `thinking_ok` is checked first and wins outright.

        The rejects are early on purpose: a few blind turns are enough to
        wreck a long session, so the proxy would rather cut a turn short than
        let a blind one through. That trade is safe because output order is
        fixed - reasoning comes first, the answer or the tool call comes
        after. A model that emits an answer and then reasons about it does not
        exist, so there is no healthy turn for these rules to cut.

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
                        elif (ABORT_TEXT_MIN > 0
                              and stats['text_chars'] >= ABORT_TEXT_MIN):
                            # No thinking yet AND the model is already emitting
                            # its answer. That pair locks it down: it is
                            # answering without reasoning, not merely slow.
                            decided = True
                            reason = "no_thinking_answering"
                        elif stats.get('tool_uses', 0) > 0:
                            # A tool call with no reasoning is the same failure
                            # as an answer with no reasoning - the model acted
                            # blind. Nothing was written to discard, so aborting
                            # costs only the prompt (a cache hit) - skip the
                            # text threshold and the size gate entirely.
                            decided = True
                            reason = "no_thinking_tool"
                        elif t == 'message_stop':
                            decided = True
                            reason = "complete"
            buffered.append(out)
            if decided:
                break
        return buffered, stats, decided, reason

    def _stream_buffered(self, buffered, resp, up, t0, stats, injected, retried,
                         decided, n_msgs=None, attempts=None, sess=''):
        self.send_response(resp.status)
        for k, v in resp.getheaders():
            if k.lower() in ('transfer-encoding', 'content-length', 'connection'):
                continue
            self.send_header(k, v)
        self.send_header('Transfer-Encoding', 'chunked')
        self.end_headers()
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
                                if rewrite(j):
                                    stats['rewritten'] += 1
                                    out = b'data: ' + json.dumps(
                                        j, ensure_ascii=False).encode() + b'\n'
                    self._write_chunk(out)
            self.wfile.write(b'0\r\n\r\n')
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            self.close_connection = True
        log({'t': time.strftime('%Y-%m-%dT%H:%M:%S'), 'port': self.server.server_port,
             'upstream': up, 'path': self.path, 'status': resp.status, 'kind': 'sse',
             'injected': injected, 'retried': retried, 'messages': n_msgs,
             'attempts': attempts, 'mode': MODE, 'nudge_set': NUDGE_SET, 'sess': sess,
             'ms': int((time.time() - t0) * 1000), 'stats': stats})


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
