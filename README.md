# pangram-gate

A Claude Code hook that stops AI-sounding prose before it leaves your machine.

Every commit message, PR body, markdown file, Slack / X / email MCP call and chat draft Claude makes is scored with [Pangram](https://www.pangram.com)'s AI detection API first. If the text reads as AI-written, the tool call is denied and Claude gets the score and the flagged passages back, so it rewrites the text in plain words and tries again.

![pangram-gate blocking an AI apology](demo/pangram-gate-block.png)

## Install

**1. Claude Code** (one command, from your shell):

```sh
claude plugin install pangram-gate --marketplace mister36/pangram-gate
```

Or inside a session: `/plugin marketplace add mister36/pangram-gate`, then `/plugin install pangram-gate@pangram-gate`.

**1. Claude Desktop** (1.52386.0 or later for hooks in chats): in plugin settings, add the marketplace `mister36/pangram-gate` and install `pangram-gate`. Its hooks then run in chats, tasks and local Code sessions. Teams can require it by adding the marketplace to `allowedPluginMarketplaces` with `installationPreference: "required"` ([docs](https://claude.com/docs/third-party/claude-desktop/hooks)).

**2. Add your Pangram key** (both apps read this file):

```sh
mkdir -p ~/.config/pangram-gate && printf %s "$KEY" > ~/.config/pangram-gate/api_key && chmod 600 ~/.config/pangram-gate/api_key
```

`PANGRAM_API_KEY` in the environment also works and takes precedence over the file. Claude Desktop doesn't inherit your shell exports, so use the file there.

Needs `python3` (3.8+) on PATH. No pip, no npm.

### About the Pangram key

- Create the key under **API / MCP** at [pangram.com/apikey](https://www.pangram.com/apikey).
- The API is prepaid. A new account has a $0.00 API balance, and the free plan's web credits don't apply to it, so the first check returns `HTTP 402 Insufficient credits` until you add funds. The Add funds dialog takes custom amounts, and $5 went through.
- Text costs $0.05 per 100 words. With the 50-word minimum, the cache and the default $2/day cap, everyday use costs cents.
- Without a key, or with no balance, the gate fails open: the call goes through with a one-line warning. Set `PANGRAM_GATE_FAIL_CLOSED=1` to block in those cases.

## What it checks

| Tool call | Prose pulled out |
| --- | --- |
| `Bash` (Claude Desktop: `mcp__workspace__bash`) `git commit` / `tag -a` / `notes` | `-m` / `--message`, heredoc `$(cat <<EOF ...)` bodies |
| `Bash` `gh pr` / `issue` / `release` / `api` | `--title`, `--body`, `-f body=` |
| `Bash` `curl` to webhooks, `cat > notes.md <<EOF` | JSON `text` fields, heredoc content |
| `Write` / `Edit` / `MultiEdit` on `.md .mdx .txt .rst .adoc` | the new content |
| `mcp__*` tools whose action sends or posts (`post_message`, `send_email`, `create_tweet`, ...) | `text`, `body`, `message`, `subject`, nested Slack blocks |

| Chat reply (`Stop` hook) when you asked for a draft (draft, write, reply, post, email, ...) | the quoted or fenced draft, else the whole reply |

Read-only MCP tools (`search_*`, `get_*`, `list_*`, ...) are never scored. Code, URLs, code fences and markdown syntax are stripped before scoring. Text under 50 words is skipped.

## How it decides

1. Clean the prose and hash it. A cached verdict (30 days, `~/.cache/pangram-gate/`) is reused without an API call.
2. Reserve the estimated cost against the daily cap. Over the cap, the hook warns and lets the call through.
3. `POST /task` to Pangram, poll `GET /task/{id}` until `STAGE_SUCCESS`.
4. Score = `fraction_ai + fraction_ai_assisted`. Above the threshold, the hook prints Claude Code's deny decision:

```json
{
  "systemMessage": "■ 100% AI · BLOCKED by pangram-gate · slack post message (threshold 50%)",
  "hookSpecificOutput": {
    "hookEventName": "PreToolUse",
    "permissionDecision": "deny",
    "permissionDecisionReason": "pangram-gate blocked this slack post message: Pangram rates it 100% AI-written ...\n\nFlagged passages:\n  - [AI-Generated 1.00] \"We sincerely apologize ...\"\n\nRewrite it the way the user would actually write it ..."
  }
}
```

For a chat draft, the `Stop` hook returns `{"decision": "block", "reason": ...}` instead, so Claude rewrites the draft before the turn ends. It never fires when `stop_hook_active` is set, so there is one rewrite pass per turn and no loop.

Human text produces no output, so your normal permission prompts still apply. Any error (no key, network, timeout, Pangram outage) fails open with a one-line warning, unless you set `PANGRAM_GATE_FAIL_CLOSED=1`.

## Configuration

| Variable | Default | |
| --- | --- | --- |
| `PANGRAM_API_KEY` | | required |
| `PANGRAM_GATE_KEY_FILE` | `~/.config/pangram-gate/api_key` | key file when the env var is unset |
| `PANGRAM_GATE_STOP` | `drafts` | chat drafts: `drafts`, `all` replies, or `off` |
| `PANGRAM_GATE_THRESHOLD` | `0.50` | block above this AI share |
| `PANGRAM_GATE_MIN_WORDS` | `50` | skip shorter text |
| `PANGRAM_GATE_DAILY_CAP_USD` | `2.00` | local spend cap per UTC day |
| `PANGRAM_GATE_USD_PER_100_WORDS` | `0.05` | your plan's price, for the cap |
| `PANGRAM_GATE_MODEL` | `default` | any selector from `GET /models` |
| `PANGRAM_GATE_MCP_PATTERN` | send, post, reply, ... | regex on the MCP action name |
| `PANGRAM_GATE_FILE_EXTS` | `.md,.mdx,.markdown,.txt,.rst,.adoc` | files to score |
| `PANGRAM_GATE_CACHE_DIR` | `~/.cache/pangram-gate` | cache + spend ledger |
| `PANGRAM_GATE_CACHE_TTL_DAYS` | `30` | |
| `PANGRAM_GATE_TIMEOUT` | `40` | seconds per check |
| `PANGRAM_GATE_FAIL_CLOSED` | off | deny when Pangram can't be reached |
| `PANGRAM_GATE_DISABLE` | off | turn the gate off |
| `PANGRAM_GATE_MOCK` | off | offline heuristic scorer, no key needed |

## Live results

Checked against the real API (Pangram 4.2, `model: default`) on Dec 29, 2026:

| Text | Pangram | pangram-gate |
| --- | --- | --- |
| Corporate AI apology, as a `git commit -m` | 100% AI | denied, with the flagged passage |
| Same apology as a chat draft (`Stop` hook) | 100% AI | `decision: block` |
| A 2007 Hacker News comment, as a Slack post | 0% (Human) | allowed, no output |
| Huckleberry Finn, chapter 1, as a Slack post | 0% (Human) | allowed, no output |

Also run inside the real Claude Code CLI (2.1.358), installed with the one-line command above. `claude plugin validate` passes. In a `claude -p` session, the model's replies came from a scripted local stand-in for the Anthropic API, and the Pangram calls were real:

- `PreToolUse`: the apology `git commit` was denied, and Claude got the score and flagged passage back as the tool error. The human-written retry committed.
- `Stop`: the AI draft was blocked once, Claude got the feedback, and the rewritten reply ended the turn with no second block or loop.

Pangram scores an LLM's attempt at a casual human-sounding rewrite as AI too. In practice the gate pushes Claude to write shorter and plainer, or to hand the wording back to you. Expect a few loops before something passes.

## Try it without a key

```sh
python3 scripts/pangram_gate.py --demo            # mock scorer: blocks a corporate apology, passes a rewrite
echo "some draft" | python3 scripts/pangram_gate.py --check -
```

## Tests

```sh
python3 -m unittest discover -s tests -v
```

The suite runs the real hook as a subprocess against a local fake of Pangram's async API and checks the exact stdin/stdout contract, caching, threshold, spend cap, fail-open paths and extraction.

`demo/render.py` regenerates the demo video from mock-mode hook output (the offline heuristic scorer, not the live API).

## License

MIT
