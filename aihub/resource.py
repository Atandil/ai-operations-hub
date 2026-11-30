"""Per-task resource summary built from measurements the worker already has (no extra calls).

Provider tokens cover the whole session. Prompt bytes measure only text passed by the worker,
and wall time is measured separately for execution and administration."""


def _n(value):
    return f'{value:,}' if isinstance(value, int) else '?'


def resource_line(metrics, asana=None):
    """One compact human line; '?' marks data the provider or worker did not report."""
    m = metrics or {}
    if 'total_tokens' in m:
        tokens = f'tokens total {_n(m["total_tokens"])} (no in/out/cache split)'
    else:
        tokens = (f'tokens in {_n(m.get("input_tokens"))} / out {_n(m.get("output_tokens"))} / cache write '
                  f'{_n(m.get("cache_creation_input_tokens"))} / cache read {_n(m.get("cache_read_input_tokens"))}')
    cost = f'${m["total_cost_usd"]:.2f}' if isinstance(m.get('total_cost_usd'), (int, float)) else 'not reported'
    parts = [tokens, f'cost {cost}', f'{_n(m.get("num_turns"))} turns']
    if 'agent_seconds' in m:
        admin = round(m.get('admin_pre_seconds', 0) + m.get('admin_post_seconds', 0), 1)
        parts.append(f'wall {m.get("wall_seconds", "?")}s = execution {m["agent_seconds"]}s + admin {admin}s '
                     f'(workspace {m.get("admin_pre_seconds", "?")}s, commit/integrate/deploy {m.get("admin_post_seconds", "?")}s)')
    else:
        parts.append(f'wall {m.get("wall_seconds", "?")}s')
    if 'prompt_bytes' in m:
        fixed = m['prompt_bytes'] - m.get('brief_bytes', 0) if 'brief_bytes' in m else None
        parts.append(f'worker prompt {m["prompt_bytes"]} B' + (f' (brief {m["brief_bytes"]} B, wrapper text {fixed} B)' if fixed is not None else ''))
    if asana:
        parts.append(f'Asana this sync {asana.get("requests", 0)} requests ({asana.get("reads", 0)} read, '
                     f'{asana.get("writes", 0)} write, {asana.get("cache_hits", 0)} cache hits)')
    return ('Resources: ' + '; '.join(parts) + '. Tokens are session totals; not split between administration '
            'and execution (provider does not attribute phases).')
