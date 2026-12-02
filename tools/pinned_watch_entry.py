"""Watch-only entry for the reviewed delivery overlay and pinned Core."""

import argparse
import contextlib
import hashlib
import json
import math
import os
from pathlib import Path
from queue import Empty, Queue
import sys
from threading import Thread
import time
import urllib.request

MAX_RESPONSE_BYTES = 512 * 1024
MAX_SAMPLE_AGE_SECONDS = 60
SOCKET_TIMEOUT_SECONDS = 20


def load_shared(extension, expected):
    path = extension / 'tools/pinned_delivery_entry.py'
    body = path.read_bytes()
    if hashlib.sha256(body).hexdigest() != expected:
        raise ValueError('Unreviewed shared delivery loader')
    namespace = {'__name__': 'watch_shared_delivery', '__file__': str(path)}
    exec(compile(body, str(path), 'exec'), namespace)
    return namespace


def watch_client(actions, github):
    class WatchActionsClient(actions.ActionsClient):
        """Let Watch acquire stream ownership before publishing its Actions fence."""

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.pending_fence = None
            self.owner_base = None
            self.owner_write_started = False

        def _request(self, method, route, payload=None):
            return diagnosed_request(super()._request, self.case_id, method, route, payload)

        def fence_write(self, old, value):
            if value['phase'] == 'open':
                if self.pending_fence is not None or self.admitted or self.run['kind'] != 'watch':
                    raise github.StoreConflict('Watch fence staging refused')
                self.pending_fence = old, value
                return
            return super().fence_write(old, value)

        def read(self, repo, branch, path=github.STORE_PATH):
            record = super().read(repo, branch, path)
            if (self.admitted and self.pending_fence is not None
                    and not self.owner_write_started and path == github.STORE_PATH):
                self.owner_base = record
            return record

        def update(self, repo, branch, expected_blob_sha, body, write_id, path=github.STORE_PATH):
            if self.pending_fence is not None:
                actions.watch_checkpoint('watch_owner_intent')
                self.check_owner_intent(repo, branch, expected_blob_sha, body, write_id, path)
                self.owner_write_started = True
            return super().update(repo, branch, expected_blob_sha, body, write_id, path)

        def check_owner_intent(self, repo, branch, expected_blob_sha, body, write_id, path):
            binding = self.journal.binding
            if (not self.admitted or self.owner_base is None or self.owner_write_started
                    or (repo, branch, path) != (binding['repo'], binding['branch'], github.STORE_PATH)
                    or expected_blob_sha != self.owner_base['blob_sha']):
                raise github.StoreConflict('Watch owner precondition refused')
            expected = json.loads(self.owner_base['body'])
            proposed = json.loads(body)
            snapshot = expected['snapshot']
            control = snapshot['control']
            owner = proposed['snapshot']['control']['owner']
            if (control['owner'] is not None or control['mode'] != 'active'
                    or not isinstance(owner, dict)
                    or set(owner) != {'repository', 'run_id', 'run_attempt', 'nonce'}
                    or (owner['repository'], owner['run_id'], owner['run_attempt'])
                        != (repo, self.run['id'], self.run['attempt'])
                    or not isinstance(owner['nonce'], str)
                    or len(owner['nonce']) != 32
                    or any(char not in '0123456789abcdef' for char in owner['nonce'])):
                raise github.StoreConflict('Watch owner mutation refused')
            control['owner'] = owner
            expected.update(revision=expected['revision'] + 1, write_id=write_id,
                            parent_digest=expected['body_digest'], body_digest=actions.digest(snapshot))
            if actions.canonical(expected).encode('utf-8') != body:
                raise github.StoreConflict('Only the Watch owner may change before the fence')

        def finalize_confirmation(self, repo, branch, commit_sha):
            super().finalize_confirmation(repo, branch, commit_sha)
            if self.pending_fence is not None and branch == self.journal.binding['branch']:
                actions.watch_checkpoint('watch_fence_publish')
                # GitHubStore._write calls this only after checking the exact
                # mutation and its parent. The inherited method rechecks the
                # stream head and ends the owner request before opening a case
                # for the fence. A fence failure aborts __enter__ before use.
                super().fence_write(*self.pending_fence)
                self.pending_fence = None

    return WatchActionsClient


def read_bytes(request, seconds):
    # Socket timeouts restart on progress. A trickling response must not keep
    # this Watch slot alive. A detached read can only complete its public GET.
    result = Queue(maxsize=1)
    started = time.monotonic()

    def receive():
        try:
            with urllib.request.urlopen(request, timeout=seconds) as response:
                body = response.read(MAX_RESPONSE_BYTES + 1)
        except Exception as exc:
            result.put(exc)
        else:
            result.put(body)

    Thread(target=receive, daemon=True).start()
    try:
        value = result.get(timeout=max(0, seconds - (time.monotonic() - started)))
    except Empty:
        raise ValueError('Watch spot wall deadline exceeded') from None
    if time.monotonic() - started >= seconds:
        raise ValueError('Watch spot wall deadline exceeded')
    if isinstance(value, Exception):
        raise value
    return value


class WatchSpot:
    """Supply one validated snapshot to both passes of the existing Watch code."""

    def __init__(self, main, schedule):
        self.main = main
        self.schedule = schedule
        self.rows = None
        self.started = None
        self.slot = self.deadline = self.last_ms = None

    def clock(self):
        now = time.time_ns() // 1_000_000
        if not self.last_ms <= now < self.deadline:
            raise ValueError('Watch deadline or clock refused')
        self.last_ms = now
        return now

    def check(self):
        now = self.clock()
        if (self.rows is None or time.monotonic() - self.started >= MAX_SAMPLE_AGE_SECONDS
                or self.rows[-1][0] != now // self.main.CANDLE_MS * self.main.CANDLE_MS
                or self.rows[-1][6] <= now):
            raise ValueError('Watch spot observation expired or wrong candle')

    def read(self):
        if self.slot is not None:
            raise ValueError('Watch spot observation was already requested')
        self.slot = int(os.environ['BTC_DELIVERY_EXPECTED_START_MS'])
        self.deadline = self.schedule.deadline('watch', self.slot)
        self.last_ms = self.slot
        request = urllib.request.Request(self.main.SPOT_URL, headers={'User-Agent': 'btc-signal-app'})
        for backoff in (2, 4, None):
            remaining = (self.deadline - self.clock()) / 1000
            self.started = time.monotonic()
            try:
                body = read_bytes(request, min(SOCKET_TIMEOUT_SECONDS, remaining))
                if len(body) > MAX_RESPONSE_BYTES:
                    raise ValueError('Watch spot response exceeds bound')
                raw = json.loads(body)
                break
            except (OSError, UnicodeError, json.JSONDecodeError):
                if backoff is None or self.clock() + backoff * 1000 >= self.deadline:
                    raise ValueError('Watch spot read failed') from None
                time.sleep(backoff)
        self.rows = self.validate(raw)
        self.check()

    def validate(self, raw):
        if not isinstance(raw, list) or not 31 <= len(raw) <= self.main.LIMIT:
            raise ValueError('Incomplete Watch spot history')
        period = self.main.CANDLE_MS
        previous = None
        for row in raw:
            if not isinstance(row, list) or len(row) < 7:
                raise ValueError('Invalid Watch spot row')
            start, end = row[0], row[6]
            if (type(start) is not int or type(end) is not int or start <= 0 or start % period
                    or end != start + period - 1 or (previous is not None and start != previous + period)):
                raise ValueError('Invalid Watch spot chronology')
            o, h, l, c = map(float, row[1:5])
            if not all(math.isfinite(x) and x > 0 for x in (o, h, l, c)) or not l <= min(o, c) <= max(o, c) <= h:
                raise ValueError('Invalid Watch spot price')
            previous = start
        return raw

    def __iter__(self):
        # Health/state work may take time after admission. Recheck at consumption
        # as well, without replacing the strategy's own observation clock.
        self.check()
        return iter(self.rows)


def diagnosed_request(request, case_id, method, route, payload):
    """Preserve the original exception. Record only the operation and numeric status."""
    from urllib.error import HTTPError

    try:
        return request(method, route, payload)
    except Exception as exc:
        if method in ('GET', 'PUT'):
            operation = 'write' if method == 'PUT' else 'readback' if case_id else 'read'
            # The pinned HTTP adapters wrap HTTPError, sometimes with "from None".
            # Neither provider strings nor request/response data enter the log.
            current = exc
            seen = set()
            status = None
            while current is not None and id(current) not in seen:
                seen.add(id(current))
                if isinstance(current, HTTPError):
                    if type(current.code) is int and 400 <= current.code <= 599:
                        status = current.code
                    break
                current = current.__cause__ or current.__context__
            exc.watch_request_detail = operation, status
        raise


def http_detail(exc):
    detail = getattr(exc, 'watch_request_detail', None)
    if not isinstance(detail, tuple) or len(detail) != 2:
        return ''
    operation, status = detail
    if operation not in ('read', 'write', 'readback'):
        return ''
    suffix = ' operation=' + operation
    if type(status) is int and 400 <= status <= 599:
        suffix += ' http_status=' + str(status)
    return suffix


def run(args, phase):
    phase[0] = 'extension'
    shared = load_shared(args.extension, args.shared_sha256)
    entry = shared['install'](args.core, args.extension, args.manifest_sha256)
    actions = sys.modules['actions_delivery']
    github = sys.modules['github_delivery']
    original_client = actions.ActionsClient
    spot = WatchSpot(entry.runner.main, entry.schedule)
    phase[0] = 'watch_runtime_binding'
    phases = shared['WATCH_PHASES'] | {'watch_spot', 'watch_owner_intent', 'watch_fence_publish'}

    def checkpoint(stage):
        if stage not in phases:
            return
        if stage == 'watch_fence_acquire':
            # The slot and the previous fence have been validated. Fetch the
            # market sample before the first write, which is the owner PUT.
            phase[0] = 'watch_spot'
            spot.read()
        elif stage in ('watch_before_store', 'watch_store_read', 'watch_store_acquire'):
            phase[0] = stage
            spot.check()
        phase[0] = stage

    token = actions.watch_phase.set(checkpoint)
    try:
        actions.ActionsClient = watch_client(actions, github)
        entry.run_runtime(args.runtime, 'watch', args.data_dir, watch_raw=spot)
    except Exception as exc:
        reason = shared['watch_error'](exc) if phase[0] in phases else 'refused_or_halted'
        return reason + http_detail(exc)
    finally:
        actions.ActionsClient = original_client
        actions.watch_phase.reset(token)
    return None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--core', type=Path, required=True)
    parser.add_argument('--extension', type=Path, required=True)
    parser.add_argument('--shared-sha256', required=True)
    parser.add_argument('--manifest-sha256', required=True)
    parser.add_argument('--runtime', required=True)
    parser.add_argument('--data-dir', required=True)
    phase = ['arguments']
    reason = 'refused_or_halted'
    try:
        with open(os.devnull, 'w') as sink, contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
            reason = run(parser.parse_args(), phase)
    except BaseException:
        pass
    if reason is None:
        return 0
    print('delivery phase='+phase[0]+' reason='+reason, file=sys.stderr)
    return 20


if __name__ == '__main__':
    raise SystemExit(main())
