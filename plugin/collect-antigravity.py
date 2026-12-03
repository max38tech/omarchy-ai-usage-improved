#!/usr/bin/python3
"""Antigravity tokens from SQLite protobufs and account quotas from Code Assist.

Field numbers are taken from the descriptors embedded in the installed agy:
CortexStepGeneratorMetadata.chat_model (1), ChatModelMetadata.usage (4),
ModelUsageStats.{input,output,cache_write,cache_read}_tokens (2,3,4,5).
No prompts, tool results, or credentials are included in the output/cache.
"""
import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import fcntl
import json
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

HOME = Path.home()
ROOT = HOME / '.gemini/antigravity-cli'
STATE = Path(os.environ.get('XDG_STATE_HOME', str(HOME / '.local/state'))) / 'omarchy/agents'
USAGE = STATE / 'usage/antigravity.json'
CACHE = STATE / 'antigravity-stats.json'
TOKEN = ROOT / 'antigravity-oauth-token'
ENDPOINTS = {'daily-cloudcode-pa.googleapis.com', 'cloudcode-pa.googleapis.com',
             'autopush-cloudcode-pa.googleapis.com'}
TOKEN_KEYS = {2: 'inputTokens', 3: 'outputTokens', 4: 'cacheCreationInputTokens',
              5: 'cacheReadInputTokens'}


def varint(data, pos=0):
    value = shift = 0
    while pos < len(data) and shift < 70:
        byte = data[pos]
        pos += 1
        value |= (byte & 127) << shift
        if byte < 128:
            return value, pos
        shift += 7
    raise ValueError('Invalid protobuf varint')


def fields(data):
    """Decode only wire values; length-delimited fields remain opaque bytes."""
    result = defaultdict(list)
    pos = 0
    while pos < len(data):
        tag, pos = varint(data, pos)
        number, wire = tag >> 3, tag & 7
        if not number:
            raise ValueError('Invalid protobuf field')
        if wire == 0:
            value, pos = varint(data, pos)
        elif wire == 2:
            size, pos = varint(data, pos)
            value = data[pos:pos + size]
            pos += size
            if len(value) != size:
                raise ValueError('Truncated protobuf field')
        elif wire in (1, 5):
            size = 8 if wire == 1 else 4
            value = data[pos:pos + size]
            pos += size
            if len(value) != size:
                raise ValueError('Truncated protobuf number')
        else:
            raise ValueError('Unsupported protobuf wire type')
        result[number].append(value)
    return result


def first(message, number, default=None):
    return message.get(number, [default])[0]


def nested(message, number):
    return fields(first(message, number, b''))


def text(message, number):
    value = first(message, number, b'')
    return value.decode('utf-8', errors='replace') if isinstance(value, bytes) else ''


def indices(message):
    for buffer in message.get(2, []):
        if isinstance(buffer, int):
            yield buffer
        else:
            pos = 0
            while pos < len(buffer):
                value, pos = varint(buffer, pos)
                yield value


def day_from_metadata(metadata):
    seconds = first(nested(metadata, 1), 1)
    return datetime.fromtimestamp(seconds).strftime('%Y-%m-%d') if seconds else ''


def read_json(path, fallback):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return fallback


def atomic_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, prefix='.' + path.name,
                                         delete=False) as out:
            temporary = out.name
            json.dump(value, out)
            out.write('\n')
        os.replace(temporary, path)
    finally:
        if temporary and os.path.exists(temporary):
            os.unlink(temporary)


def collect_local(force=False):
    now = datetime.now()
    today = now.strftime('%Y-%m-%d')
    day_tokens = Counter()
    day_sessions = defaultdict(set)
    model_usage = defaultdict(Counter)
    day_models = defaultdict(lambda: defaultdict(Counter))
    seen = set()
    warnings = []
    prompts = Counter()
    try:
        with (ROOT / 'history.jsonl').open() as history:
            for line in history:
                try:
                    row = json.loads(line)
                    prompts[datetime.fromtimestamp(float(row['timestamp']) / 1000).strftime('%Y-%m-%d')] += 1
                except (ValueError, KeyError, TypeError, OverflowError, OSError):
                    continue
    except FileNotFoundError:
        pass
    databases = sorted((ROOT / 'conversations').glob('*.db'))
    cached = read_json(CACHE, {}) if not force else {}
    new_cache = {}
    calls = 0
    for database in databases:
        # Include SQLite WAL changes: active conversations need no checkpoint.
        signature = []
        for file in (database, Path(str(database) + '-wal')):
            try:
                stat = file.stat()
                signature.append([stat.st_mtime_ns, stat.st_size])
            except FileNotFoundError:
                signature.append(None)
        previous = cached.get(database.name, {})
        records = previous.get('records') if previous.get('signature') == signature else None
        if records is None:
            records = []
            try:
                with sqlite3.connect(database.as_uri() + '?mode=ro', uri=True, timeout=3) as connection:
                    connection.execute('PRAGMA query_only=ON')
                    metadata = {idx: fields(blob) for idx, blob in connection.execute(
                        'SELECT idx,metadata FROM steps WHERE metadata IS NOT NULL')}
                    executions = {}
                    for step in metadata.values():
                        date = day_from_metadata(step)
                        if date:
                            executions.setdefault(text(step, 12), date)
                    has_generations = connection.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='gen_metadata'").fetchone()
                    if has_generations:
                        for idx, blob in connection.execute('SELECT idx,data FROM gen_metadata ORDER BY idx'):
                            generation = fields(blob)
                            chat = nested(generation, 1)
                            usage = nested(chat, 4)
                            if not usage:
                                continue
                            date = next((day_from_metadata(metadata[i]) for i in indices(generation)
                                         if i in metadata and day_from_metadata(metadata[i])), '')
                            date = date or executions.get(text(generation, 4), '')
                            if not date:
                                warnings.append('A generation has no recorded date')
                                continue
                            model = text(chat, 21) or text(chat, 22) or text(chat, 19)
                            model = model or ('Model ' + str(first(usage, 1, first(chat, 3, 0))))
                            record = {'date': date, 'model': model,
                                      'request': text(usage, 7) or text(usage, 11) or f'{database.stem}:{idx}',
                                      'tokens': {key: int(first(usage, field, 0))
                                                 for field, key in TOKEN_KEYS.items()}}
                            records.append(record)
                    else:
                        # Older CLI databases can carry the usage directly on steps.
                        for idx, step in metadata.items():
                            usage = nested(step, 9)
                            if not usage:
                                continue
                            date = day_from_metadata(step)
                            info = nested(step, 24)
                            model = text(info, 20) or text(info, 8) or text(info, 12)
                            model = model or ('Model ' + str(first(usage, 1, 0)))
                            if date:
                                records.append({'date': date, 'model': model,
                                                'request': text(usage, 7) or text(usage, 11) or f'{database.stem}:{idx}',
                                                'tokens': {key: int(first(usage, field, 0))
                                                           for field, key in TOKEN_KEYS.items()}})
                new_cache[database.name] = {'signature': signature, 'records': records}
            except (sqlite3.Error, ValueError, TypeError, OverflowError, OSError):
                warnings.append('Could not read ' + database.name)
                records = previous.get('records', [])
        else:
            new_cache[database.name] = previous
        for record in records:
            request = record['request']
            if request in seen:
                continue
            seen.add(request)
            calls += 1
            date, model, tokens = record['date'], record['model'], record['tokens']
            day_tokens[date] += sum(tokens.values())
            day_sessions[date].add(database.stem)
            model_usage[model].update(tokens)
            day_models[date][model].update(tokens)
    atomic_json(CACHE, new_cache)
    recent = [(now - timedelta(days=n)).strftime('%Y-%m-%d') for n in range(6, -1, -1)]
    return {'id': 'antigravity', 'name': 'Antigravity CLI', 'ready': bool(calls),
            'activityOnly': False, 'hasLocalStats': bool(calls), 'hasPromptStats': True,
            'totalPrompts': sum(prompts.values()), 'totalSessions': len(databases),
            'activeDays': len(set(day_tokens) | set(prompts)), 'todayPrompts': prompts[today],
            'todaySessions': len(day_sessions[today]), 'todayTotalTokens': day_tokens[today],
            'todayTokensByModel': {model: sum(tokens.values()) for model, tokens in day_models[today].items()},
            'recentDays': [{'date': day, 'messageCount': day_tokens[day]} for day in recent],
            'modelUsage': {model: dict(tokens) for model, tokens in model_usage.items() if sum(tokens.values())},
            'localStatsWarning': '; '.join(sorted(set(warnings))), 'recordedModelCalls': calls,
            '_day_models': day_models, '_today': today, '_recent': recent}


class AccountError(Exception):
    pass


def account_request(host, method, token, body):
    request = urllib.request.Request('https://' + host + '/v1internal:' + method,
        data=json.dumps(body).encode(), headers={'Authorization': 'Bearer ' + token,
        'Content-Type': 'application/json', 'User-Agent': 'antigravity-cli/omarchy-usage'})
    try:
        with urllib.request.urlopen(request, timeout=12) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        # Never echo request headers, tokens, or account response bodies.
        raise AccountError(f'{method}: HTTP {error.code}') from None
    except (urllib.error.URLError, TimeoutError, ValueError, OSError):
        raise AccountError(f'{method}: connection failed') from None


def account_host():
    # Honor the actual CLI environment (daily/prod) instead of guessing a tier.
    logs = sorted((ROOT / 'log').glob('cli-*.log'), reverse=True)
    for log in logs[:3]:
        try:
            content = log.read_text(errors='replace')
            hosts = re.findall(r'https://([a-z-]+\.googleapis\.com)/v1internal:(?:loadCodeAssist|fetchAvailableModels)', content)
            for host in reversed(hosts):
                if host in ENDPOINTS:
                    return host
        except OSError:
            continue
    return 'cloudcode-pa.googleapis.com'


def token_valid(token):
    try:
        expiry = datetime.fromisoformat(token.get('expiry', '').replace('Z', '+00:00'))
        return expiry.timestamp() > time.time() + 30
    except (ValueError, TypeError, AttributeError):
        return False


def read_stored_token():
    candidates = []
    secret_tool = shutil.which('secret-tool') or '/usr/bin/secret-tool'
    try:
        proc = subprocess.run(
            [secret_tool, 'lookup', 'service', 'gemini', 'username', 'antigravity'],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5, check=False)
        if proc.returncode == 0 and proc.stdout.strip():
            keyring_data = json.loads(proc.stdout)
            if isinstance(keyring_data.get('token'), dict):
                candidates.append(keyring_data['token'])
    except (OSError, subprocess.TimeoutExpired, ValueError):
        pass
    stored = read_json(TOKEN, {})
    if isinstance(stored.get('token'), dict):
        candidates.append(stored['token'])
    for candidate in candidates:
        if token_valid(candidate) and candidate.get('access_token'):
            return candidate
    return candidates[0] if candidates else {}


def refresh_agy_token():
    # Let agy use its own OAuth client and keyring to refresh its credentials.
    # `models` is a read-only account command; it does not start an LLM turn.
    agy = shutil.which('agy') or str(HOME / '.local/bin/agy')
    try:
        subprocess.run([agy, 'models'], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=25, check=False)
    except (OSError, subprocess.TimeoutExpired):
        pass
    return read_stored_token()


def access_token(force_refresh=False):
    token = refresh_agy_token() if force_refresh else read_stored_token()
    if not force_refresh and not token_valid(token):
        token = refresh_agy_token()
    value = token.get('access_token', '')
    if not value:
        raise AccountError('Sign in to Antigravity CLI to load account limits.')
    if not token_valid(token):
        raise AccountError('Stored Antigravity token is expired and could not be refreshed. Run `agy` to sign in.')
    return value


def normalize_limits(summary, quota, models):
    limits = []
    seen = set()
    groups = summary.get('groups') or []
    buckets = [(None, b) for b in summary.get('buckets', [])]
    for group in groups:
        buckets.extend((group.get('displayName'), bucket) for bucket in group.get('buckets', []))
    for group, bucket in buckets:
        if bucket.get('disabled') or 'remainingFraction' not in bucket:
            continue
        fraction = float(bucket['remainingFraction'])
        if not math.isfinite(fraction):
            continue
        window = str(bucket.get('window') or '')
        label = str(bucket.get('displayName') or window or bucket.get('bucketId') or 'Limit')
        # The panel meters show USED allowance; server labels say Remaining.
        title = re.sub(r'\s+(?:Limit\s+)?Remaining$', '', label, flags=re.I)
        title = re.sub(r'\s+Limit$', '', title, flags=re.I)
        if 'five hour' in title.lower() or window.lower() == '5h':
            title = 'Session (5-hour)'
        elif 'week' in title.lower() or 'week' in window.lower():
            title = 'Weekly'
        elif 'day' in title.lower() or 'daily' in title.lower():
            title = 'Daily'
        elif window and window.lower() not in title.lower():
            title += ' · ' + window
        if group and group.lower() not in title.lower():
            title = group + ' · ' + title
        key = (bucket.get('bucketId', title), window)
        if key in seen:
            continue
        seen.add(key)
        limits.append({'label': title, 'title': title, 'percent': max(0.0, min(1.0, 1.0 - fraction)),
                       'resetsAt': bucket.get('resetTime', '')})

    # Also inspect model-level quota buckets from retrieveUserQuota and fetchAvailableModels.
    # First-party Gemini models are reported here rather than in retrieveUserQuotaSummary.
    all_buckets = list(quota.get('buckets') or [])
    if not all_buckets and models.get('models'):
        for m_id, m in models['models'].items():
            qinfo = m.get('quotaInfo') or {}
            if 'remainingFraction' in qinfo:
                all_buckets.append({'modelId': m_id, 'remainingFraction': qinfo['remainingFraction'],
                                    'resetTime': qinfo.get('resetTime', '')})

    gemini_buckets = {}
    other_buckets = {}
    for b in all_buckets:
        m_id = str(b.get('modelId') or '').lower()
        if 'remainingFraction' not in b or b.get('disabled'):
            continue
        frac = float(b['remainingFraction'])
        if not math.isfinite(frac):
            continue
        rt = b.get('resetTime', '')
        if 'argon' in m_id:
            k = ('Gemini 4 Argon', rt, round(frac, 5))
            other_buckets[k] = {'group': 'Gemini 4 Argon', 'fraction': frac, 'resetTime': rt}
        elif 'gemini' in m_id:
            # Group Gemini models sharing the same quota bucket (resetTime + fraction)
            k = (rt, round(frac, 5))
            if k not in gemini_buckets:
                gemini_buckets[k] = {'fraction': frac, 'resetTime': rt}
        else:
            # If 3p models weren't covered by summary groups, capture them
            if not any('claude' in l['title'].lower() or 'gpt' in l['title'].lower() for l in limits):
                if 'claude' in m_id or 'gpt' in m_id:
                    k = ('Claude and GPT models', rt, round(frac, 5))
                    other_buckets[k] = {'group': 'Claude and GPT models', 'fraction': frac, 'resetTime': rt}
                elif m_id not in ('chat_20706', 'chat_23310') and not m_id.startswith('tab_'):
                    name = models.get('models', {}).get(b.get('modelId', ''), {}).get('displayName') or b.get('modelId')
                    if name:
                        k = (name, rt, round(frac, 5))
                        other_buckets[k] = {'group': name, 'fraction': frac, 'resetTime': rt}

    def infer_window_title(rt):
        if not rt:
            return 'Session (5-hour)'
        try:
            dt_reset = datetime.fromisoformat(rt.replace('Z', '+00:00'))
            now = datetime.now(timezone.utc)
            diff_hours = (dt_reset - now).total_seconds() / 3600.0
            if diff_hours > 24:
                return 'Weekly'
            if diff_hours > 5.5:
                return 'Daily'
            return 'Session (5-hour)'
        except Exception:
            return 'Session (5-hour)'

    for (rt, _), data in gemini_buckets.items():
        frac = data['fraction']
        w_title = infer_window_title(rt)
        title = f'Gemini · {w_title}'
        key = ('gemini', rt)
        if key not in seen:
            seen.add(key)
            limits.append({'label': title, 'title': title, 'percent': max(0.0, min(1.0, 1.0 - frac)),
                           'resetsAt': data['resetTime']})

    for (grp, rt, _), data in other_buckets.items():
        frac = data['fraction']
        w_title = infer_window_title(rt)
        title = f'{grp} · {w_title}'
        key = (grp, rt)
        if key not in seen:
            seen.add(key)
            limits.append({'label': title, 'title': title, 'percent': max(0.0, min(1.0, 1.0 - frac)),
                           'resetsAt': data['resetTime']})

    def limit_sort_key(entry):
        t = entry['title'].lower()
        is_argon = 'argon' in t
        is_gemini = 'gemini' in t and not is_argon
        is_3p = 'claude' in t or 'gpt' in t
        is_weekly = 'week' in t or '7-day' in t
        is_daily = 'daily' in t
        if is_gemini:
            priority = 0 if not (is_weekly or is_daily) else (2 if is_weekly else 1)
        elif is_argon:
            priority = 3 if not (is_weekly or is_daily) else (5 if is_weekly else 4)
        elif is_3p:
            priority = 6 if not (is_weekly or is_daily) else (8 if is_weekly else 7)
        else:
            priority = 9
        return (priority, entry['title'])

    limits.sort(key=limit_sort_key)
    return limits


def collect_limits_from_agy_cli():
    agy = shutil.which('agy') or str(HOME / '.local/bin/agy')
    try:
        proc = subprocess.run(
            [agy, '--print', '/usage'],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=15,
            check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        return None

    if proc.returncode != 0 or not proc.stdout.strip():
        return None

    pattern_tsv = re.compile(r'^([^\t]+)\t([^\t]+)\t(\d+)%\t([^\t]+)$')
    pattern_spaces = re.compile(r'^(.*?)\s{2,}(.*?)\s{2,}(\d+)%\s{2,}(.*)$')
    limits = []
    seen = set()
    local_tz = datetime.now().astimezone().tzinfo

    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line or line.lower().startswith('quota:'):
            continue
        m = pattern_tsv.match(line) or pattern_spaces.match(line)
        if not m:
            continue
        group, label, pct_str, reset_str = m.groups()
        try:
            pct_left = int(pct_str)
        except ValueError:
            continue
        pct_used = max(0.0, min(1.0, (100 - pct_left) / 100.0))

        iso_reset = ''
        reset_str = reset_str.strip()
        if 'T' in reset_str:
            iso_reset = reset_str
        else:
            try:
                parts = reset_str.split()
                if len(parts) >= 2:
                    dt = datetime.strptime(f'{parts[0]} {parts[1]}', '%Y-%m-%d %H:%M')
                    iso_reset = dt.replace(tzinfo=local_tz).isoformat()
            except Exception:
                iso_reset = reset_str

        grp_lower = group.lower()
        lbl_lower = label.lower()

        if 'week' in lbl_lower:
            window = 'Weekly'
        elif 'five hour' in lbl_lower or '5h' in lbl_lower or 'session' in lbl_lower:
            window = 'Session (5-hour)'
        elif 'day' in lbl_lower or 'daily' in lbl_lower:
            window = 'Daily'
        else:
            window = label

        if 'argon' in grp_lower or 'argon' in lbl_lower:
            grp = 'Gemini 4 Argon'
        elif 'gemini' in grp_lower:
            grp = 'Gemini'
        elif 'claude' in grp_lower or 'gpt' in grp_lower:
            grp = 'Claude and GPT models'
        else:
            grp = group

        title = f'{grp} · {window}'
        if title not in seen:
            seen.add(title)
            limits.append({
                'label': title,
                'title': title,
                'percent': pct_used,
                'resetsAt': iso_reset
            })

    if not limits:
        return None

    def cli_sort_key(entry):
        t = entry['title'].lower()
        is_argon = 'argon' in t
        is_gemini = 'gemini' in t and not is_argon
        is_3p = 'claude' in t or 'gpt' in t
        is_weekly = 'week' in t or '7-day' in t
        is_daily = 'daily' in t
        if is_gemini:
            priority = 0 if not (is_weekly or is_daily) else (2 if is_weekly else 1)
        elif is_argon:
            priority = 3 if not (is_weekly or is_daily) else (5 if is_weekly else 4)
        elif is_3p:
            priority = 6 if not (is_weekly or is_daily) else (8 if is_weekly else 7)
        else:
            priority = 9
        return (priority, entry['title'])

    limits.sort(key=cli_sort_key)
    return limits


def collect_account():
    # Attempt agy CLI usage report concurrently with account metadata
    with ThreadPoolExecutor(max_workers=2) as init_pool:
        f_cli = init_pool.submit(collect_limits_from_agy_cli)

        token = access_token()
        host = account_host()
        load = {}
        try:
            load = account_request(host, 'loadCodeAssist', token,
                                   {'metadata': {'ideType': 'ANTIGRAVITY', 'platform': 'LINUX_AMD64'}})
        except AccountError as error:
            if 'HTTP 401' in str(error):
                try:
                    token = access_token(force_refresh=True)
                    load = account_request(host, 'loadCodeAssist', token,
                                           {'metadata': {'ideType': 'ANTIGRAVITY', 'platform': 'LINUX_AMD64'}})
                except AccountError:
                    pass

    tier = load.get('paidTier') or load.get('currentTier') or {}
    tier_label = tier.get('name') or tier.get('id') or load.get('g1Tier', '')

    cli_limits = None
    try:
        cli_limits = f_cli.result()
    except Exception:
        pass

    if cli_limits:
        return {'limits': cli_limits, 'tierLabel': tier_label,
                'usageStatusText': '', 'authHelpText': '', 'retryAdvised': False,
                'limitsUpdatedAt': datetime.now(timezone.utc).isoformat()}

    project = load.get('cloudaicompanionProject') or ''
    if isinstance(project, dict):
        project = project.get('id', '')
    if not project:
        try:
            project = (ROOT / 'cache/default_project_id.txt').read_text().strip()
        except OSError:
            pass
    body = {'project': project} if project else {}
    errors = []
    with ThreadPoolExecutor(max_workers=3) as pool:
        f_summary = pool.submit(account_request, host, 'retrieveUserQuotaSummary', token, body)
        f_quota = pool.submit(account_request, host, 'retrieveUserQuota', token, body)
        f_models = pool.submit(account_request, host, 'fetchAvailableModels', token, body)

        summary, quota, models = {}, {}, {}
        try:
            summary = f_summary.result()
        except AccountError as error:
            errors.append(str(error))
        try:
            quota = f_quota.result()
        except AccountError as error:
            errors.append(str(error))
        try:
            models = f_models.result()
        except AccountError as error:
            errors.append(str(error))

    limits = normalize_limits(summary, quota, models)
    if not limits:
        raise AccountError('; '.join(errors) or 'The account returned no quota meters.')
    return {'limits': limits, 'tierLabel': tier_label,
            'usageStatusText': '', 'authHelpText': '', 'retryAdvised': False,
            'limitsUpdatedAt': datetime.now(timezone.utc).isoformat()}


def friendly_model_name(name):
    clean = re.sub(r'^(?:Model\s+)?gemini-', 'Gemini ', name, flags=re.I)
    clean = re.sub(r'-trial$', ' (Trial)', clean, flags=re.I)
    clean = re.sub(r'-tiered$', ' (Tiered)', clean, flags=re.I)
    clean = re.sub(r'-n$', ' (N)', clean, flags=re.I)
    return clean


def build_quota_groups(limits, day_models, model_usage, today, recent):
    group_defs = [
        {
            'id': 'gemini',
            'name': 'Gemini (Flash & Pro)',
            'limit_match': lambda t: 'gemini' in t.lower() and 'argon' not in t.lower(),
            'model_match': lambda m: 'gemini' in m.lower() and 'argon' not in m.lower()
        },
        {
            'id': 'argon',
            'name': 'Gemini 4 Argon',
            'limit_match': lambda t: 'argon' in t.lower(),
            'model_match': lambda m: 'argon' in m.lower()
        },
        {
            'id': '3p',
            'name': 'Claude and GPT models',
            'limit_match': lambda t: 'claude' in t.lower() or 'gpt' in t.lower(),
            'model_match': lambda m: 'claude' in m.lower() or 'gpt' in m.lower()
        }
    ]

    model_stats = defaultdict(lambda: {'today': 0, 'week': 0, 'total': 0})
    for m, counter in model_usage.items():
        tokens = sum(counter.values()) if isinstance(counter, dict) else int(counter)
        model_stats[m]['total'] = tokens

    for d in recent:
        for m, counter in day_models.get(d, {}).items():
            tokens = sum(counter.values()) if isinstance(counter, dict) else int(counter)
            model_stats[m]['week'] += tokens

    for m, counter in day_models.get(today, {}).items():
        tokens = sum(counter.values()) if isinstance(counter, dict) else int(counter)
        model_stats[m]['today'] += tokens

    quota_groups = []
    for gdef in group_defs:
        g_limits = []
        for l in limits:
            t = l.get('title', '') or l.get('label', '')
            if gdef['limit_match'](t):
                window_part = re.sub(r'^(?:Gemini|Gemini 4 Argon|Claude and GPT models)\s*·\s*', '', t)
                g_limits.append({
                    'label': window_part,
                    'title': window_part,
                    'percent': l.get('percent', 0.0),
                    'resetsAt': l.get('resetsAt', '')
                })

        g_today = sum(v['today'] for m, v in model_stats.items() if gdef['model_match'](m))
        g_week = sum(v['week'] for m, v in model_stats.items() if gdef['model_match'](m))
        g_total = sum(v['total'] for m, v in model_stats.items() if gdef['model_match'](m))
        g_models = [
            {'name': friendly_model_name(m), 'total': v['total'], 'week': v['week'], 'today': v['today']}
            for m, v in model_stats.items() if gdef['model_match'](m) and v['total'] > 0
        ]
        g_models.sort(key=lambda x: x['total'], reverse=True)

        quota_groups.append({
            'id': gdef['id'],
            'name': gdef['name'],
            'limits': g_limits,
            'todayTokens': g_today,
            'weekTokens': g_week,
            'totalTokens': g_total,
            'models': g_models
        })

    return quota_groups


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--force', action='store_true')
    parser.add_argument('--limits-only', action='store_true')
    parser.add_argument('--local-only', action='store_true', help='Rebuild token statistics without account requests')
    args = parser.parse_args()
    STATE.mkdir(parents=True, exist_ok=True)
    with (STATE / 'antigravity.lock').open('w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        old = read_json(USAGE, {})
        record = collect_local(force=args.force)
        # Carry the previous live limits through local-only updates and outages.
        for key in ('limits', 'tierLabel', 'limitsUpdatedAt', 'quotaGroups'):
            record[key] = old.get(key, [] if key in ('limits', 'quotaGroups') else '')
        if not args.local_only:
            try:
                record.update(collect_account())
            except (AccountError, ValueError, TypeError, KeyError) as error:
                record['usageStatusText'] = 'Account limits could not be refreshed'
                record['authHelpText'] = str(error) if isinstance(error, AccountError) else 'Unexpected account response format.'
                record['retryAdvised'] = 'connection failed' in record['authHelpText']
                if record.get('limitsUpdatedAt'):
                    record['authHelpText'] += ' Showing limits last fetched at ' + record['limitsUpdatedAt'] + '.'
        day_models = record.pop('_day_models', {})
        today = record.pop('_today', '')
        recent = record.pop('_recent', [])
        record['quotaGroups'] = build_quota_groups(
            record.get('limits', []),
            day_models,
            record.get('modelUsage', {}),
            today,
            recent
        )
        record['ready'] = bool(record['recordedModelCalls'] or record['limits'])
        atomic_json(USAGE, record)
        print(json.dumps(record))


if __name__ == '__main__':
    main()
