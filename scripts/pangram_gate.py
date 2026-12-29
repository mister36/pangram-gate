#!/usr/bin/env python3
"""pangram-gate: a Claude Code PreToolUse hook that stops AI-sounding prose
before it leaves your machine.

Reads the hook event on stdin, pulls the outbound prose out of the tool call
(commit messages, PR bodies, markdown files, Slack / X / email MCP calls),
scores it with Pangram's AI detection API, and denies the call when the AI
share is over the threshold. Standard library only.
"""

import datetime
import hashlib
import json
import math
import os
import re
import shlex
import sys
import time
import urllib.error
import urllib.request

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

VERSION = "0.1.0"
DEFAULT_API_BASE = "https://text.external-api.pangram.com"
DEFAULT_MCP_PATTERN = (
    r"send|post|reply|create|publish|comment|message|draft|tweet|mail|"
    r"update|write|chat|respond|submit|share"
)
DEFAULT_FILE_EXTS = ".md,.mdx,.markdown,.txt,.rst,.adoc"
PROSE_KEYS = {
    "text", "message", "body", "content", "markdown", "description", "comment",
    "caption", "post", "tweet", "status", "html", "note", "reply", "subject",
    "title", "summary", "notes", "msg", "plain_text", "text_content",
}
HUMAN_LABEL = "Human Written"
# Claude Desktop's Claude tab runs shell commands as mcp__workspace__bash.
SHELL_TOOLS = {"Bash", "mcp__workspace__bash"}
DRAFT_ASK = re.compile(
    r"\b(draft|write|rewrite|reword|compose|reply|respond|post|tweet|thread|email|e-mail|message|dm|text|"
    r"letter|note|caption|bio|announce|announcement|blurb|copy|statement|apology|pitch|cover letter|essay|"
    r"newsletter|linkedin|slack|summary for)\b", re.I)
_READ_ONLY = re.compile(r"(search|get|list|read|fetch|find|query|lookup|describe|download|view|count|check)", re.I)
TERMINAL_STAGES = {"STAGE_SUCCESS", "STAGE_FAILED"}


# ---------------------------------------------------------------- config

def _env_float(name, default):
    try:
        return float(os.environ[name])
    except (KeyError, ValueError):
        return default


def _env_flag(name):
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _key_file(env):
    """GUI apps (Claude Desktop) don't inherit shell exports, so also read a key file."""
    path = env.get("PANGRAM_GATE_KEY_FILE") or os.path.join(
        env.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "pangram-gate", "api_key")
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


class Config:
    def __init__(self, env=None):
        env = os.environ if env is None else env
        self.api_key = env.get("PANGRAM_API_KEY", "").strip() or _key_file(env)
        self.api_base = env.get("PANGRAM_GATE_API_BASE", DEFAULT_API_BASE).rstrip("/")
        self.model = env.get("PANGRAM_GATE_MODEL", "default")
        self.threshold = _env_float("PANGRAM_GATE_THRESHOLD", 0.50)
        self.min_words = int(_env_float("PANGRAM_GATE_MIN_WORDS", 50))
        self.daily_cap = _env_float("PANGRAM_GATE_DAILY_CAP_USD", 2.00)
        self.usd_per_100 = _env_float("PANGRAM_GATE_USD_PER_100_WORDS", 0.05)
        self.timeout = _env_float("PANGRAM_GATE_TIMEOUT", 40)
        self.cache_ttl_days = _env_float("PANGRAM_GATE_CACHE_TTL_DAYS", 30)
        self.mock = _env_flag("PANGRAM_GATE_MOCK")
        self.disabled = _env_flag("PANGRAM_GATE_DISABLE")
        self.fail_closed = _env_flag("PANGRAM_GATE_FAIL_CLOSED")
        self.verbose = _env_flag("PANGRAM_GATE_VERBOSE")
        self.stop_mode = env.get("PANGRAM_GATE_STOP", "drafts").strip().lower() or "drafts"
        self.mcp_pattern = re.compile(env.get("PANGRAM_GATE_MCP_PATTERN", DEFAULT_MCP_PATTERN), re.I)
        exts = env.get("PANGRAM_GATE_FILE_EXTS", DEFAULT_FILE_EXTS)
        self.file_exts = tuple(e.strip().lower() for e in exts.split(",") if e.strip())
        default_cache = os.path.join(
            env.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache"),
            "pangram-gate",
        )
        self.cache_dir = env.get("PANGRAM_GATE_CACHE_DIR") or default_cache


# ---------------------------------------------------------------- prose cleanup

_FENCE = re.compile(r"(```|~~~)[^\n]*\n.*?(\n\1|\Z)", re.S)
_INLINE_CODE = re.compile(r"`[^`\n]*`")
_URL = re.compile(r"https?://\S+|www\.\S+")
_HTML = re.compile(r"<[^>]{1,200}>")
_MD_LINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_TRAILER = re.compile(
    r"^\s*(co-authored-by|signed-off-by|reviewed-by|change-id|generated with|"
    r"\W*generated with \[?claude code).*$",
    re.I | re.M,
)
_WORD = re.compile(r"[A-Za-z0-9\u00C0-\u024F'\u2019]+")


def clean_prose(text):
    text = _FENCE.sub(" ", text)
    text = _INLINE_CODE.sub(" ", text)
    text = _MD_LINK.sub(r"\1", text)
    text = _URL.sub(" ", text)
    text = _HTML.sub(" ", text)
    text = _TRAILER.sub("", text)
    text = re.sub(r"^\s{0,3}(#{1,6}|>|[-*+]|\d+[.)])\s+", "", text, flags=re.M)
    text = re.sub(r"(\*\*|__|~~)", "", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n\s*", "\n\n", text)
    return text.strip()


def word_count(text):
    return len(_WORD.findall(text))


# ---------------------------------------------------------------- extraction

_HEREDOC = re.compile(
    r"<<-?[ \t]*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1([^\n]*)\n(.*?)\n[ \t]*\2[ \t]*(?=\n|\)|$)",
    re.S,
)
_OUTBOUND_CMD = re.compile(
    r"\bgit\s+(?:-\S+\s+)*(?:commit|tag|notes)\b|\bgh\s+(?:pr|issue|release|gist|api)\b|"
    r"\bglab\s|\bmail\b|\bsendmail\b|\bmutt\b|\bmsmtp\b|hooks\.slack\.com|"
    r"slack\.com/api|api\.(?:twitter|x)\.com|discord(?:app)?\.com/api|"
    r"(?:>|\btee\b)\s*['\"]?[^\s'\";|&]+\.(?:md|mdx|markdown|txt|rst|adoc)\b",
    re.I,
)
_SEGMENT_BREAKS = {"&&", "||", ";", "|", "&", "(", ")", ";;", "|&"}
_GIT_FLAGS = {"-m", "--message"}
_GH_FLAGS = {"-t", "--title", "-b", "--body", "-n", "--notes"}


def _split_heredocs(command):
    bodies = []

    def repl(m):
        bodies.append(m.group(4))
        return "__PANGRAM_HEREDOC__" + m.group(3) + "\n"

    return _HEREDOC.sub(repl, command), bodies


def _tokens(command):
    lex = shlex.shlex(command, posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    lex.commenters = ""
    return list(lex)


def _segments(tokens):
    seg = []
    for tok in tokens:
        if tok in _SEGMENT_BREAKS:
            if seg:
                yield seg
            seg = []
        else:
            seg.append(tok)
    if seg:
        yield seg


def _json_prose(value, out, depth=0):
    if depth > 8:
        return
    if isinstance(value, dict):
        for k, v in value.items():
            if isinstance(v, str) and k.lower() in PROSE_KEYS:
                out.append(v)
            else:
                _json_prose(v, out, depth + 1)
    elif isinstance(value, list):
        for v in value:
            _json_prose(v, out, depth + 1)


def _flag_values(seg, flags):
    vals, i = [], 0
    while i < len(seg):
        tok = seg[i]
        if tok in flags and i + 1 < len(seg):
            vals.append(seg[i + 1])
            i += 2
            continue
        for f in flags:
            if f.startswith("--") and tok.startswith(f + "="):
                vals.append(tok[len(f) + 1:])
            elif not f.startswith("--") and tok.startswith(f) and len(tok) > len(f) and f in {"-m"}:
                vals.append(tok[len(f):])
        i += 1
    return vals


def _from_segment(seg):
    prog = os.path.basename(seg[0]) if seg else ""
    texts, label = [], None
    if prog == "git":
        sub = next((t for t in seg[1:] if not t.startswith("-")), "")
        if sub in {"commit", "tag", "notes"}:
            texts += _flag_values(seg, _GIT_FLAGS)
            label = "git %s message" % sub
    elif prog in {"gh", "glab"}:
        texts += _flag_values(seg, _GH_FLAGS)
        for i, tok in enumerate(seg[:-1]):
            if tok in {"-f", "-F", "--field", "--raw-field"}:
                key, _, val = seg[i + 1].partition("=")
                if key.lower() in PROSE_KEYS:
                    texts.append(val)
        kind = next((t for t in seg[1:] if not t.startswith("-")), "")
        label = {"pr": "pull request", "issue": "issue", "release": "release notes"}.get(kind, "%s %s" % (prog, kind))
    elif prog == "curl":
        for i, tok in enumerate(seg[:-1]):
            if tok in {"-d", "--data", "--data-raw", "--data-binary", "--json"}:
                payload = seg[i + 1]
                try:
                    _json_prose(json.loads(payload), texts)
                except ValueError:
                    for part in payload.split("&"):
                        key, _, val = part.partition("=")
                        if key.lower() in PROSE_KEYS:
                            texts.append(urllib.request.unquote(val.replace("+", " ")))
        label = "HTTP request body"
    texts = [t for t in texts if "__PANGRAM_HEREDOC__" not in t and not t.startswith("$(")]
    return texts, label


def extract_bash(command):
    if not command or not _OUTBOUND_CMD.search(command):
        return None
    stripped, heredocs = _split_heredocs(command)
    texts, label = [], None
    try:
        tokens = _tokens(stripped)
    except ValueError:
        tokens = []
    for seg in _segments(tokens):
        seg_texts, seg_label = _from_segment(seg)
        if seg_texts or (seg_label and heredocs):
            label = label or seg_label
        texts += seg_texts
    texts += heredocs
    if not label:
        m = re.search(r"[^\s'\"<>|;&]+\.(?:md|mdx|markdown|txt|rst|adoc)\b", command)
        label = os.path.basename(m.group(0)) if m else "shell output"
    if not texts:
        return None
    return label, "\n\n".join(texts)


def _is_prose_file(path, cfg):
    return bool(path) and path.lower().endswith(cfg.file_exts)


def _mcp_label(tool_name):
    parts = tool_name.split("__")
    server = parts[1] if len(parts) > 1 else tool_name
    action = parts[-1] if len(parts) > 2 else ""
    return ("%s %s" % (server, action)).replace("_", " ").strip()


def extract(tool_name, tool_input, cfg):
    """Return (label, prose) for an outbound tool call, or None."""
    if not isinstance(tool_input, dict):
        return None
    if tool_name in SHELL_TOOLS:
        return extract_bash(tool_input.get("command", ""))
    if tool_name in {"Write", "Edit", "MultiEdit"}:
        path = tool_input.get("file_path", "")
        if not _is_prose_file(path, cfg):
            return None
        if tool_name == "Write":
            text = tool_input.get("content", "")
        elif tool_name == "Edit":
            text = tool_input.get("new_string", "")
        else:
            text = "\n\n".join(e.get("new_string", "") for e in tool_input.get("edits", []) if isinstance(e, dict))
        return (os.path.basename(path), text) if text else None
    if tool_name.startswith("mcp__"):
        action = tool_name.split("__")[-1]
        if _READ_ONLY.match(action) or not cfg.mcp_pattern.search(action):
            return None
        texts = []
        _json_prose(tool_input, texts)
        if not texts:
            texts = [v for v in tool_input.values() if isinstance(v, str) and word_count(v) >= 8]
        return (_mcp_label(tool_name), "\n\n".join(texts)) if texts else None
    return None


# ---------------------------------------------------------------- local state

def _now():
    return time.time()


def _today():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")


def _read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = "%s.%d.tmp" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, sort_keys=True)
    os.replace(tmp, path)


class _Lock:
    def __init__(self, path):
        self.path = path
        self.fh = None

    def __enter__(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self.fh = open(self.path, "a")
        if fcntl:
            fcntl.flock(self.fh, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        if fcntl:
            fcntl.flock(self.fh, fcntl.LOCK_UN)
        self.fh.close()


def cache_key(text, model):
    return hashlib.sha256((model + "\0" + text).encode("utf-8")).hexdigest()


def cache_get(cfg, key):
    entry = _read_json(os.path.join(cfg.cache_dir, "results", key + ".json"), None)
    if not entry or _now() - entry.get("checked_at", 0) > cfg.cache_ttl_days * 86400:
        return None
    return entry


def cache_put(cfg, key, entry):
    entry = dict(entry, checked_at=_now())
    _write_json(os.path.join(cfg.cache_dir, "results", key + ".json"), entry)


def estimate_cost(words, cfg):
    return math.ceil(max(words, 1) / 100.0) * cfg.usd_per_100


def reserve_spend(cfg, cost):
    """Atomically reserve today's spend. Returns (ok, spent_before)."""
    path = os.path.join(cfg.cache_dir, "spend.json")
    with _Lock(path + ".lock"):
        ledger = _read_json(path, {})
        day = _today()
        spent = float(ledger.get(day, {}).get("usd", 0.0))
        if spent + cost > cfg.daily_cap + 1e-9:
            return False, spent
        rec = ledger.setdefault(day, {"usd": 0.0, "checks": 0})
        rec["usd"] = round(spent + cost, 6)
        rec["checks"] = int(rec.get("checks", 0)) + 1
        for old in sorted(ledger)[:-14]:
            del ledger[old]
        _write_json(path, ledger)
        return True, spent


def refund_spend(cfg, cost):
    path = os.path.join(cfg.cache_dir, "spend.json")
    with _Lock(path + ".lock"):
        ledger = _read_json(path, {})
        rec = ledger.get(_today())
        if rec:
            rec["usd"] = round(max(0.0, float(rec.get("usd", 0)) - cost), 6)
            rec["checks"] = max(0, int(rec.get("checks", 1)) - 1)
            _write_json(path, ledger)


# ---------------------------------------------------------------- Pangram API

class PangramError(Exception):
    pass


def _request(cfg, method, path, body=None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(cfg.api_base + path, data=data, method=method)
    req.add_header("x-api-key", cfg.api_key)
    req.add_header("Accept", "application/json")
    req.add_header("User-Agent", "pangram-gate/" + VERSION)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=min(cfg.timeout, 20)) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:200]
        raise PangramError("HTTP %d from Pangram: %s" % (e.code, detail.strip()))
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise PangramError("could not reach Pangram: %s" % e)


def pangram_detect(text, cfg):
    """POST /task, then poll GET /task/{id} until a terminal stage."""
    task = _request(cfg, "POST", "/task", {"text": text, "model": cfg.model})
    task_id = task.get("task_id")
    if not task_id:
        raise PangramError("Pangram returned no task_id")
    deadline, delay = _now() + cfg.timeout, 0.3
    while True:
        res = _request(cfg, "GET", "/task/" + urllib.request.quote(task_id, safe=""))
        stage = res.get("stage")
        if stage == "STAGE_SUCCESS":
            return res
        if stage == "STAGE_FAILED":
            raise PangramError("Pangram task failed: %s" % res.get("headline", ""))
        if _now() + delay > deadline:
            raise PangramError("Pangram task timed out after %.0fs" % cfg.timeout)
        time.sleep(delay)
        delay = min(delay * 1.6, 1.5)


_AI_TELLS = [
    r"\bsincerely apologi[sz]e", r"\bdeeply regret", r"\bany inconvenience", r"\brest assured",
    r"\bwe understand (how|the|that)", r"\bcommitted to\b", r"\btransparen(t|cy)\b",
    r"\bvalued (customers?|community|partners?)", r"\bunwavering", r"\bdelve", r"\bseamless",
    r"\bat the heart of", r"\bplease don'?t hesitate", r"\bthank you for your (patience|understanding)",
    r"\bwe take (this|your)", r"\bfell short", r"\bleverag", r"\brobust", r"\bholistic",
    r"\bin today'?s (fast|digital)", r"\bnavigat(e|ing) (the|this)", r"\bensur(e|ing) (that|a|the)",
    r"\bthorough (review|investigation)", r"\bour (top|highest) priority", r"\bshould you have",
    r"\bfoster", r"\btestament to", r"\bcomprehensive", r"\bheartfelt", r"\bmoving forward",
]
_SENTENCE = re.compile(r"[^.!?\n]+[.!?]*")


def mock_detect(text):
    """Deterministic offline stand-in for Pangram's response shape."""
    sentences = [m.group(0) for m in _SENTENCE.finditer(text) if m.group(0).strip()]
    windows, cursor = [], 0
    for i in range(0, len(sentences), 2):
        chunk = "".join(sentences[i:i + 2]).strip()
        start = text.find(chunk, cursor)
        cursor = start + len(chunk)
        hits = sum(1 for p in _AI_TELLS if re.search(p, chunk, re.I))
        score = 0.02 if hits == 0 else min(0.999, 0.62 + 0.13 * hits)
        label = "AI-Generated" if score >= 0.75 else ("AI-Assisted" if score >= 0.4 else HUMAN_LABEL)
        windows.append({
            "text": chunk, "label": label, "ai_assistance_score": round(score, 3),
            "confidence": "High" if hits >= 2 or hits == 0 else "Medium",
            "start_index": start, "end_index": cursor, "word_count": word_count(chunk),
        })
    total = sum(w["word_count"] for w in windows) or 1
    frac = lambda lab: round(sum(w["word_count"] for w in windows if w["label"] == lab) / total, 3)
    f_ai, f_assist = frac("AI-Generated"), frac("AI-Assisted")
    short = "AI" if f_ai + f_assist > 0.9 else ("Human" if f_ai + f_assist < 0.1 else "Mixed")
    return {
        "stage": "STAGE_SUCCESS", "text": text, "version": "mock", "headline": short,
        "prediction_short": short, "fraction_ai": f_ai, "fraction_ai_assisted": f_assist,
        "fraction_human": round(1 - f_ai - f_assist, 3), "windows": windows,
    }


# ---------------------------------------------------------------- verdict

def summarize(result):
    ai = float(result.get("fraction_ai") or 0)
    assisted = float(result.get("fraction_ai_assisted") or 0)
    flagged = [
        {"text": re.sub(r"\s+", " ", w.get("text", "")).strip(),
         "score": float(w.get("ai_assistance_score") or 0), "label": w.get("label", "")}
        for w in result.get("windows") or []
        if w.get("label") and w.get("label") != HUMAN_LABEL
    ]
    flagged.sort(key=lambda w: -w["score"])
    return {
        "score": round(min(1.0, ai + assisted), 4),
        "fraction_ai": ai, "fraction_ai_assisted": assisted,
        "prediction": result.get("prediction_short") or result.get("headline") or "",
        "version": result.get("version", ""), "flagged": flagged[:3],
    }


def _snip(text, n=180):
    return text if len(text) <= n else text[: n - 1].rstrip() + "\u2026"


def deny_reason(label, verdict, cfg, words):
    lines = [
        "pangram-gate blocked this %s: Pangram rates it %d%% AI-written (threshold %d%%, %d words)."
        % (label, round(verdict["score"] * 100), round(cfg.threshold * 100), words),
    ]
    if verdict["flagged"]:
        lines.append("")
        lines.append("Flagged passages:")
        for w in verdict["flagged"]:
            lines.append('  - [%s %.2f] "%s"' % (w["label"] or "AI", w["score"], _snip(w["text"])))
    lines += [
        "",
        "Rewrite it the way the user would actually write it: shorter, specific, plain words, "
        "concrete facts over reassurance, no stock apologies or corporate filler. "
        "Then retry the same tool call with the rewritten text.",
    ]
    return "\n".join(lines)


def hook_deny(reason, banner):
    return {
        "systemMessage": banner,
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        },
    }


def evaluate(event, cfg):
    """Return the hook's stdout payload as a dict, or None to stay silent."""
    if cfg.disabled:
        return None
    name = event.get("hook_event_name", "PreToolUse")
    if name == "Stop":
        return evaluate_stop(event, cfg)
    if name != "PreToolUse":
        return None
    found = extract(event.get("tool_name", ""), event.get("tool_input") or {}, cfg)
    if not found:
        return None
    label = found[0]
    res = score(found[0], found[1], cfg)
    if not isinstance(res, tuple):
        return res
    verdict, cached, words = res
    if verdict["score"] > cfg.threshold:
        return hook_deny(deny_reason(label, verdict, cfg, words), _banner(label, verdict, cfg, cached))
    return _pass_note(label, verdict, cfg, cached)


def evaluate_stop(event, cfg):
    """Gate a chat draft (Claude Desktop / Claude Code reply) before the turn ends."""
    if cfg.stop_mode == "off" or event.get("stop_hook_active"):
        return None  # one rewrite pass per turn, never a loop
    message = event.get("last_assistant_message") or _last_assistant_text(event.get("transcript_path"))
    if not message:
        return None
    draft = _quoted_draft(message)
    if draft is None:
        if cfg.stop_mode != "all" and not DRAFT_ASK.search(_last_user_text(event.get("transcript_path"))):
            return None
        draft = message
    label = "chat draft"
    res = score(label, draft, cfg)
    if not isinstance(res, tuple):
        return {"systemMessage": res["systemMessage"]} if res else None
    verdict, cached, words = res
    if verdict["score"] > cfg.threshold:
        return {
            "decision": "block",
            "reason": deny_reason(label, verdict, cfg, words).replace(
                "Then retry the same tool call with the rewritten text.",
                "Then reply again with only the rewritten draft."),
            "systemMessage": _banner(label, verdict, cfg, cached),
        }
    return _pass_note(label, verdict, cfg, cached)


def score(label, raw, cfg):
    """Return (verdict, cached, words), None when too short, or a soft-fail payload."""
    prose = clean_prose(raw)
    words = word_count(prose)
    if words < cfg.min_words:
        return None
    key = cache_key(prose, "mock" if cfg.mock else cfg.model)
    verdict = cache_get(cfg, key)
    cached = verdict is not None
    if not cached:
        if cfg.mock:
            verdict = summarize(mock_detect(prose))
        else:
            if not cfg.api_key:
                return _soft_fail(cfg, "PANGRAM_API_KEY is not set, %d-word %s was not checked" % (words, label))
            cost = estimate_cost(words, cfg)
            ok, spent = reserve_spend(cfg, cost)
            if not ok:
                return _soft_fail(cfg, "daily cap $%.2f reached ($%.2f spent), %d-word %s was not checked"
                                  % (cfg.daily_cap, spent, words, label))
            try:
                verdict = summarize(pangram_detect(prose, cfg))
            except PangramError as e:
                refund_spend(cfg, cost)
                return _soft_fail(cfg, "%s; %s was not checked" % (e, label))
        cache_put(cfg, key, verdict)
    return verdict, cached, words


def _banner(label, verdict, cfg, cached):
    top = verdict["flagged"][0]["text"] if verdict.get("flagged") else ""
    return "\u25a0 %d%% AI \u00b7 BLOCKED by pangram-gate \u00b7 %s (threshold %d%%)%s%s" % (
        round(verdict["score"] * 100), label, round(cfg.threshold * 100), " \u00b7 cached" if cached else "",
        "\n  flagged: \u201c%s\u201d" % _snip(top, 90) if top else "")


def _pass_note(label, verdict, cfg, cached):
    if cfg.verbose:
        return {"systemMessage": "\u2713 %d%% AI \u00b7 PASSED pangram-gate \u00b7 %s%s"
                % (round(verdict["score"] * 100), label, " \u00b7 cached" if cached else "")}
    return None


def _quoted_draft(message):
    """The draft inside a reply: a > blockquote or a text/markdown code fence, if any."""
    fences = re.findall(r"```(?:text|markdown|md|txt|plain|email)?[ \t]*\n(.*?)```", message, re.S)
    quote = "\n".join(l[1:].lstrip() for l in message.splitlines() if l.startswith(">"))
    parts = [f for f in fences if word_count(f) >= 8] + ([quote] if word_count(quote) >= 8 else [])
    return "\n\n".join(parts) if parts else None


def _transcript_texts(path, role):
    if not path:
        return []
    try:
        with open(os.path.expanduser(path), encoding="utf-8") as f:
            lines = f.readlines()[-200:]
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        msg = rec.get("message") if isinstance(rec, dict) else None
        if not isinstance(msg, dict) or msg.get("role") != role:
            continue
        content = msg.get("content")
        if isinstance(content, str):
            out.append(content)
        elif isinstance(content, list):
            text = "\n".join(c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text")
            if text.strip():
                out.append(text)
    return out


def _last_user_text(path):
    texts = _transcript_texts(path, "user")
    return texts[-1] if texts else ""


def _last_assistant_text(path):
    texts = _transcript_texts(path, "assistant")
    return texts[-1] if texts else ""


def _soft_fail(cfg, why):
    if cfg.fail_closed:
        return hook_deny("pangram-gate could not verify this text (%s). PANGRAM_GATE_FAIL_CLOSED is on, so the "
                         "call is blocked; ask the user how to proceed." % why, "pangram-gate \u25a0 " + why)
    return {"systemMessage": "pangram-gate: " + why}


# ---------------------------------------------------------------- CLI

DEMO_APOLOGY = (
    "We sincerely apologize for the disruption you experienced during this morning's outage. "
    "We understand how frustrating it is when the tools you rely on are unavailable, and we deeply regret "
    "any inconvenience this may have caused. Please rest assured that our team conducted a thorough "
    "investigation and has implemented robust safeguards to ensure this does not happen again. "
    "We remain committed to transparency and to earning back your trust. "
    "Thank you for your patience and understanding as we continue to improve. "
    "Should you have any further questions, please don't hesitate to reach out."
)

DEMO_HUMAN = (
    "the site was down for about 40 minutes this morning, from 9:12 to 9:51 ET. that one is on us: "
    "a bad config push took out the login service and our alert went to a channel nobody was watching. "
    "it's fixed, the alert now pages whoever is on call, and we're crediting every paid account a day. "
    "reply here if anything still looks off"
)

VERMILION = "\033[48;2;217;56;30m\033[38;2;255;255;255m\033[1m"
INK = "\033[38;2;217;56;30m"
DIM = "\033[2m"
RESET = "\033[0m"


def _demo_event(text):
    return {
        "session_id": "demo", "hook_event_name": "PreToolUse",
        "tool_name": "mcp__slack__post_message", "tool_use_id": "toolu_demo",
        "tool_input": {"channel": "#customers", "text": text},
    }


def run_demo():
    os.environ["PANGRAM_GATE_MOCK"] = "1"
    cfg = Config()
    for title, text in (("corporate apology", DEMO_APOLOGY), ("human rewrite", DEMO_HUMAN)):
        out = evaluate(_demo_event(text), cfg)
        print("%s\u25cf slack post_message%s  %s(%s, %d words)%s" % ("\033[1m", RESET, DIM, title, word_count(text), RESET))
        if out and "hookSpecificOutput" in out:
            reason = out["hookSpecificOutput"]["permissionDecisionReason"]
            head, _, rest = reason.partition("\n")
            print("  %s BLOCKED %s %s%s%s" % (VERMILION, RESET, INK, head.replace("pangram-gate blocked this ", ""), RESET))
            print("\n".join("  " + DIM + l + RESET for l in rest.strip().splitlines()))
        else:
            print("  \u2713 passed, tool call proceeds")
        print()
    print(DIM + "hook stdout for the blocked call:" + RESET)
    print(json.dumps(evaluate(_demo_event(DEMO_APOLOGY), cfg), indent=2, ensure_ascii=False))
    return 0


def run_check(path):
    text = sys.stdin.read() if path == "-" else open(path, encoding="utf-8").read()
    cfg = Config()
    event = {"hook_event_name": "PreToolUse", "tool_name": "Write",
             "tool_input": {"file_path": "check.md", "content": text}}
    cfg.file_exts = (".md",)
    cfg.min_words = 1
    out = evaluate(event, cfg)
    print(json.dumps(out or {"result": "pass"}, indent=2, ensure_ascii=False))
    return 1 if out and "hookSpecificOutput" in out else 0


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["--version"]:
        print("pangram-gate " + VERSION)
        return 0
    if argv[:1] == ["--demo"]:
        return run_demo()
    if argv[:1] == ["--check"]:
        return run_check(argv[1] if len(argv) > 1 else "-")
    try:
        event = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        return 0  # never break the session on malformed input
    try:
        out = evaluate(event, Config())
    except Exception as e:  # fail open: a bug here must not block Claude
        out = {"systemMessage": "pangram-gate error: %s" % e}
    if out:
        sys.stdout.write(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
