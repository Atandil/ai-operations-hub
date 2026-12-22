"""Agent command construction, execution and result parsing for Hub workers."""
import json
import os
import re
import shutil
import time
import signal
import subprocess

from .directives import directive_lines

from . import opencode

PROVIDERS = ('codex', 'claude', 'opencode')
# Variables that could make a CLI bill an API account instead of the subscription.
API_ENV = ('ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN', 'OPENAI_API_KEY', 'CODEX_API_KEY')
# `claude auth status` authMethod values that bill the Claude subscription (verified on 2.1.310).
SUBSCRIPTION_AUTH = ('claude.ai', 'oauth_token')
SUMMARY_LIMIT = 4000
ERROR_LIMIT = 1000


class Error(ValueError):
    """Worker command or delivery failed a validation check."""


def rules(write):
    """Execution rules included in worker prompts."""
    return [
        "Follow the repository's AGENTS.md if it has one. "
        + ("Edit within authorized scope and actual tool capabilities." if write else
           "Analysis scope: leave the inspected source and production unchanged and do not deploy; temporary scripts, "
           "downloads, disposable fixtures and normal authenticated access are allowed."),
        "The wrapper publishes your report and handles authorized Git and deployment steps. "
        "Finish the task yourself: when a tool or step fails, try another route (another tool, command, host or "
        "retry) before giving up. Continue actionable authorized work until finished or a real impediment prevents it; "
        "remaining scope alone is not an impediment. Never stop for a missing capability label or approval; "
        "just attempt the operation. "
        "Use HQ-Review only for a business, authorisation or risk decision the owner has not already made "
        "(ambiguous scope, data loss, cost); put the exact question, the options and your recommendation in its reason. "
        "A failing tool, session, quota or missing access is never a decision.",
        "For authorized delivery or requested follow-ups, use HQ-Delivery, HQ-Follow-Up or HQ-Planning-Update. "
        "The final-message signals are described in docs/WORKER_SIGNALS.md of the Hub repository.",
        "End the final message with one HQ-Outcome line; exit code 0 alone never closes the task. Done and checked "
        "(read-only tasks too): HQ-Outcome: {\"status\":\"success\"}. Otherwise: HQ-Outcome: {\"status\":"
        "\"incomplete\",\"error\":\"<short stable key of the underlying error>\",\"completed\":[...],"
        "\"pending\":[...],\"effects\":\"none|known|unknown\"}. Name the concrete evidenced cause, "
        "not unfinished scope; do not invent a cause. When the next step needs something only the owner can do "
        "(an account action, a licence, a key, a check in a browser or UI they hold, an approval), add "
        "\"owner_action\":\"<that action, one line>\": the Hub treats it as an unverified claim, tries the "
        "authorised routes first and, if none works, the task ends Failed with that exact blocker (Review is only for HQ-Review decisions). "
        "Otherwise one automatic continuation per distinct error resumes from Pending. If this worker lacks a capability another "
        "worker has, add \"needs\":[\"<canonical label, e.g. ssh:host:account>\"] (a JSON list, never a string). A denied or missing ssh/sudo/api access is a `needs` label, "
        "not an owner_action.",
    ]


WEB_TOOLS = ('WebSearch', 'WebFetch')


def brief_web(brief):
    """Workers allow web search/fetch unless the brief says `HQ-Web: off`."""
    return not any(line.partition(':')[0] == 'HQ-Web' and line.partition(':')[2].strip().lower() == 'off'
                   for line in directive_lines(brief))


def command(provider, prompt, root, last_message, shell=False, web=False, extra_dirs=(), model=None):
    # Every task launches in normal execution (no plan mode, no read-only sandbox); the brief's scope, not the launch
    # mode, limits what may change, and the wrapper-owned delivery path enforces it. Trusted worker (`shell`, the Worker
    # unit): no agent sandbox or deny lists; the systemd unit hardening is the boundary.
    full = shell
    if provider == 'codex':
        # --search is a top-level codex flag (hosted web_search tool); shell network opens only for web + workspace-write.
        return ['codex', *(['--search'] if web else []), 'exec', '-C', str(root),
                '-s', 'danger-full-access' if full else 'workspace-write',
                *(['-c', 'sandbox_workspace_write.network_access=true'] if web and not full else []),
                '--color', 'never', '-o', str(last_message), prompt]
    if provider == 'claude':
        args = ['claude', '-p', prompt, '--output-format', 'json',
                '--permission-mode', 'bypassPermissions' if full else 'acceptEdits']
        allowed = [*(['Bash'] if shell else []), *(WEB_TOOLS if web else [])]
        if allowed and not full:
            args += ['--allowedTools', *allowed]
        if extra_dirs:
            args += ['--add-dir', *map(str, extra_dirs)]  # clones outside the attempt worktree
        return args
    if provider == 'opencode':
        # Non-interactive run in the attempt worktree; the config (permissions, no sharing) travels in the environment.
        return ['opencode', 'run', '--format', 'json', '-m', f'openrouter/{model or opencode.DEFAULT_MODEL}', '--dir', str(root), prompt]
    raise Error('Provider must be codex, claude or opencode.')


def child_env():
    return {key: value for key, value in os.environ.items() if key not in API_ENV}


def _capture(args):
    try:
        done = subprocess.run(args, capture_output=True, text=True, timeout=30, env=child_env())
    except (OSError, subprocess.SubprocessError) as exc:
        raise Error(f'Cannot check {args[0]} login: {exc.__class__.__name__}.') from None
    return done.stdout + done.stderr


def preflight(provider):
    """Refuse to launch unless the CLI is logged in with its subscription account."""
    if provider == 'claude':
        try:
            status = json.loads(_capture(['claude', 'auth', 'status']))
            # claude.ai = browser login; oauth_token = `claude setup-token` (requires a subscription).
            # API keys report api_key; third-party clouds report another apiProvider.
            subscription = (status.get('authMethod') in SUBSCRIPTION_AUTH and status.get('loggedIn', True)
                            and status.get('apiProvider', 'firstParty') == 'firstParty')
        except (ValueError, AttributeError):
            subscription = False
        if not subscription:
            raise Error('Claude Code is not logged in with a claude.ai subscription account.')
    elif provider == 'opencode':
        # Key and budget are checked by the worker (it holds the key file); here only that the CLI exists.
        if shutil.which('opencode') is None:
            raise Error('OpenCode CLI is not installed.')
    elif 'ChatGPT' not in _capture(['codex', 'login', 'status']):
        raise Error('Codex CLI is not logged in with a ChatGPT subscription account.')


def _kill_group(process):
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def _run(args, cwd, env, timeout, on_start=None):
    """Run one command; returns (exit code, combined output, stdout, timed_out). Never retried.

    on_start(process) lets a remote worker watch for cancellation and stop the group."""
    process = subprocess.Popen(args, cwd=cwd, env=env, text=True, stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    if on_start:
        on_start(process)
    try:
        out, err = process.communicate(timeout=timeout)
        timed_out = False
    except subprocess.TimeoutExpired:
        _kill_group(process)
        out, err = process.communicate()
        timed_out = True
    except BaseException:
        # Interrupted: stop and reap the whole group before the caller releases the lock.
        _kill_group(process)
        process.communicate()
        raise
    return process.returncode, (out or '') + (err or ''), out or '', timed_out


def parse_result(provider, exit_code, timed_out, stdout, output, last_message, *, summary_limit=SUMMARY_LIMIT):
    """Return (status, summary, error). Agent claims are recorded, never verified."""
    if timed_out:
        return 'failed', None, 'Timed out; process group killed.'
    summary, error = None, None
    if provider == 'opencode':
        summary, _, error = opencode.parse(stdout)
        summary = summary or None
        if not error and not summary and exit_code == 0:
            error = 'OpenCode produced no final message.'
    elif provider == 'claude':
        try:
            data = json.loads(stdout)
            summary = data['result']
            if not isinstance(summary, str):
                raise TypeError('Expected a text result.')
            if data.get('is_error'):
                error = summary or 'Claude Code reported an error.'
        except (ValueError, KeyError, TypeError):
            summary = None
            error = 'Could not parse Claude Code JSON output.'
    else:
        summary = (last_message or '').strip() or output.strip()[-SUMMARY_LIMIT:] or None
    if exit_code != 0:
        error = error or output.strip()[-ERROR_LIMIT:] or f'Exit code {exit_code}.'
    if error:
        return 'failed', summary[:summary_limit] if summary else None, error[-ERROR_LIMIT:]
    return 'completed', (summary or '')[:summary_limit] or None, None


def parse_usage(provider, stdout, output=''):
    """Best-effort token/cost metrics the CLI exposes; {} when it exposes none. Additive only."""
    usage = {}
    if provider == 'opencode':
        parsed = opencode.parse(stdout)[1]
        return {key: value for key, value in parsed.items() if value}
    if provider == 'claude':
        try:
            data = json.loads(stdout)
        except (ValueError, TypeError):
            return usage
        if not isinstance(data, dict):
            return usage
        counts = data.get('usage') if isinstance(data.get('usage'), dict) else {}
        for key in ('input_tokens', 'output_tokens', 'cache_creation_input_tokens', 'cache_read_input_tokens'):
            if isinstance(counts.get(key), int):
                usage[key] = counts[key]
        for key in ('num_turns', 'duration_ms', 'total_cost_usd'):
            if isinstance(data.get(key), (int, float)) and not isinstance(data.get(key), bool):
                usage[key] = data[key]
    else:
        # codex exec prints "tokens used" followed by a (possibly comma-separated) total.
        found = re.findall(r'tokens used\D{0,5}([\d,]+)', output or '')
        if found:
            usage['total_tokens'] = int(found[-1].replace(',', ''))
    return usage


def metrics(provider, stdout, output, prompt, started, **extra):
    """Per-attempt measurements for result.json: wall seconds, prompt bytes and CLI token counts.

    `extra` carries worker-measured phase fields (see resource.py); provider tokens stay unattributed."""
    return {'wall_seconds': round(time.monotonic() - started, 1), 'prompt_bytes': len(prompt.encode()),
            **parse_usage(provider, stdout, output), **extra}
