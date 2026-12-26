"""One cache sample for the provider table, charts, sessions and recent calls."""

from collections import Counter, defaultdict

from nous.llm.capabilities import provider_name
from nous.llm.openai_compat import home


def _input(row):
    if hasattr(row, "input_total_tokens"):
        return row.input_total_tokens
    if row.input_tokens_actual is None:
        return None
    return row.input_tokens_actual + (row.cache_read_tokens or 0) + (row.cache_creation_tokens or 0)


def _sum(values):
    known = [n for n in values if n is not None]
    return sum(known) if known else None


def _share(read, total):
    return round(100 * read / total, 1) if read is not None and total else None


def _calls(rows):
    return sum(getattr(row, "call_count", 1) for row in rows)


def _metrics(rows):
    reported = [r for r in rows if r.cache_read_tokens is not None]
    read = _sum(r.cache_read_tokens for r in reported)
    denominator = _sum(_input(r) for r in reported)
    return dict(
        calls=_calls(rows),
        input_tokens=_sum(_input(r) for r in rows),
        cache_read=read,
        cache_created=_sum(r.cache_creation_tokens for r in rows),
        hit_rate=_share(read, denominator),
        reported=_calls(reported),
        reported_input=denominator,
    )


def _group(rows, key):
    groups = defaultdict(list)
    for row in rows:
        groups[key(row)].append(row)
    return groups


def _provider_row(name, rows, local):
    result = dict(name=name, **_metrics(rows))
    if local:
        timed = [r for r in rows if r.duration_ms is not None]
        if timed:
            result["mean_ms"] = round(sum(r.duration_ms for r in timed) / _calls(timed))
    return result


def cache_report(entries, table, profile, provider):
    # The ring also contains requests that have not yet returned. Table rows are completed calls.
    rows = [r for r in entries if table or r.input_tokens_actual is not None]
    groups = _group(rows, lambda r: provider_name(r.model or ""))
    names = dict.fromkeys(["Claude", "ChatGPT plan"])
    local = set()
    if profile:
        for server in profile.servers:
            names[server.name] = None
            if home(server.address):
                local.add(server.name)
    names.update(dict.fromkeys(groups))
    if provider:
        rows = groups.get(provider, [])
    providers = []
    for name in names:
        if provider and name != provider:
            continue
        members = groups.get(name, [])
        item = _provider_row(name, members, name in local)
        item["models"] = [
            _provider_row(model, part, name in local)
            for model, part in sorted(_group(members, lambda r: r.model or "Unknown").items())
        ]
        providers.append(item)

    totals = _metrics(rows)
    changes = [r for r in rows if r.cache_break]
    summary = dict(
        total_calls=totals["calls"],
        total_input_tokens=totals["input_tokens"] or 0,
        total_cache_read=totals["cache_read"],
        total_cache_created=totals["cache_created"],
        overall_hit_rate=totals["hit_rate"],
        reported=totals["reported"],
        reported_input=totals["reported_input"],
        total_breaks=len(changes),
        break_rate=round(100 * len(changes) / totals["calls"], 1) if rows else 0,
        tokens_lost_to_breaks=sum(r.cache_break_tokens_lost for r in changes),
    )
    if table:
        summary.update(
            error_calls=_calls(r for r in rows if r.status == "error"), input_total=summary["total_input_tokens"]
        )
    sessions = []
    for sid, part in _group(rows, lambda r: r.session_id).items():
        values = _metrics(part)
        sessions.append(dict(session_id=sid, **values, breaks=sum(bool(r.cache_break) for r in part)))
    sessions.sort(key=lambda s: s["calls"], reverse=True)
    timeline = [
        dict(
            timestamp=r.timestamp,
            session_id=r.session_id,
            turn=r.turn_number,
            model=r.model,
            input_tokens=_input(r),
            cache_read=r.cache_read_tokens,
            cache_created=r.cache_creation_tokens,
            hit_rate=_share(r.cache_read_tokens, _input(r)),
            cache_break=r.cache_break,
            break_components=r.cache_break_components if r.cache_break else [],
            **({"id": str(r.id)} if table else {}),
        )
        for r in rows[:50]
    ]
    return dict(
        provider_names=list(names),
        providers=providers,
        summary=summary,
        break_components=Counter(key for r in changes for key in r.cache_break_components),
        sessions=sessions,
        timeline=timeline,
    )
