"""Bounded producer and verifier diagnostics over the pinned backup CLI."""
import contextlib
import hashlib
import importlib
import json
import os
from pathlib import Path


RESTORE_ATTEMPTS = {
    'previous-blocked': 'previous_package',
    'final-manifest-blocked': 'final_manifest',
    'fresh-blocked': 'independent_readback',
}

# Public labels only. Exception messages, runtime paths and frame locals can
# contain deployment data and must never be serialized into Actions logs.
RESTORE_SOURCES = {
    'core': ('tools/p3_backup_chain.py', 'tools/p4_hosted_backup.py',
             'tools/produktion_store.py', 'engine/durable_delivery.py',
             'engine/github_delivery.py', 'engine/local_publication.py',
             'engine/production_contract.py'),
    'extension': ('ops/continuous/backup/p4_backup_pair.py',),
}
RESTORE_ERROR_TYPES = frozenset({
    'AssertionError', 'BrokenPipeError', 'CalledProcessError', 'FileExistsError',
    'FileNotFoundError', 'IndexError', 'JSONDecodeError', 'KeyError', 'MemoryError',
    'OSError', 'PermissionError', 'ProcessLookupError', 'QuotaStopped', 'RuntimeError',
    'TimeoutError', 'TimeoutExpired', 'TypeError', 'UnboundLocalError', 'ValueError',
})


def restore_failure(exc, sources):
    def location(error):
        name = type(error).__name__
        result = {'type': name if name in RESTORE_ERROR_TYPES else 'other',
                  'source': None, 'line': None}
        frame = error.__traceback__
        while frame is not None:
            label = sources.get(frame.tb_frame.f_code.co_filename)
            if label is not None:
                result.update(source=label, line=frame.tb_lineno)
            frame = frame.tb_next
        return result

    origin = exc
    seen = {id(exc)}
    for _ in range(16):
        previous = origin.__cause__
        if previous is None and not origin.__suppress_context__:
            previous = origin.__context__
        if previous is None or id(previous) in seen:
            break
        seen.add(id(previous))
        origin = previous
    return {'raised': location(exc), 'origin': location(origin)}

REASONS = {
    'Shared HTTP/transfer limit': 'bounded_resource_limit',
    'Destination capacity': 'bounded_resource_limit',
    'Published target capacity': 'bounded_resource_limit',
    'Workspace disk/file limit': 'bounded_resource_limit',
    'Response byte limit': 'bounded_resource_limit',
    'Git object size budget': 'bounded_resource_limit',
    'Git process count limit': 'git_process_limit',
    'Total time budget': 'bounded_resource_limit',
    'Python memory budget': 'bounded_resource_limit',
    'Git memory budget': 'bounded_resource_limit',
    'Segment count budget': 'bounded_resource_limit',
    'Package/set byte budget': 'bounded_resource_limit',
    'Git wire byte limit': 'bounded_resource_limit',
    'Git transfer byte/short-packet limit': 'bounded_resource_limit',
    'Original occurrence already late or in future': 'occurrence_refused',
    'Bounded waiting time exceeded; no replacement slot': 'occurrence_refused',
    'Old/foreign producer occurrence': 'producer_occurrence_mismatch',
    'Actual successful producer run missing': 'producer_run_unconfirmed',
    'Source cut moved before upload': 'source_cut_or_capability',
    'Source moved during publication; no upload receipt': 'source_cut_or_capability',
    'Source moved after final public review': 'source_cut_or_capability',
    'Allowed Git source ref moved/capability unavailable': 'source_cut_or_capability',
    'Provider HTTP outcome unconfirmed': 'provider_unconfirmed',
    'Provider outcome unconfirmed': 'provider_unconfirmed',
    'Independent paired pins required': 'paired_pin_mismatch',
    'Paired deployment/history pins differ': 'paired_pin_mismatch',
    'Paired package inventory mismatch': 'inventory_mismatch',
    'Independent stream blob differs': 'stream_blob_mismatch',
    'Required fence set differs': 'fence_package_mismatch',
    'Fence package chain/hash mismatch': 'fence_package_mismatch',
    'Fence dependency/ref mismatch': 'fence_history_mismatch',
    'Missing fence ancestry': 'fence_history_mismatch',
    'Fence history bytes/hash mismatch': 'fence_history_mismatch',
    'Fence history incomplete': 'fence_history_mismatch',
    'Closed terminal fence and stream are from different cuts': 'terminal_cut_mismatch',
    'Backup moved during restore': 'inventory_changed',
    'Fence completion outside restored stream history': 'stream_ancestry_mismatch',
}


def failure_reason(exc, quota_error):
    if isinstance(exc, quota_error):
        return 'provider_quota_or_http_refusal'
    if type(exc) is ValueError and len(exc.args) == 1 and type(exc.args[0]) is str:
        code = REASONS.get(exc.args[0])
        if code:
            return code
    for kind, code in ((json.JSONDecodeError, 'invalid_json'), (FileExistsError, 'target_exists'),
                       (FileNotFoundError, 'required_file_missing'), (TimeoutError, 'time_limit'),
                       (OSError, 'local_io_failed'), (ValueError, 'validation_refused')):
        if isinstance(exc, kind):
            return code
    return 'refused'


def execute(core, extension, loader_hash, manifest_hash, source_hash, pair_hash, mode='producer'):
    phase = 'loader_binding'
    budget = None
    reason = 'refused'
    restore_attempt = None
    restore_step = None
    restore_error = None
    try:
        with open(os.devnull, 'w') as sink, contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
            if mode not in ('producer', 'verifier'):
                raise ValueError()
            loader = extension / 'tools/pinned_delivery_entry.py'
            raw = loader.read_bytes()
            if hashlib.sha256(raw).hexdigest() != loader_hash:
                raise ValueError()
            scope = {'__name__': 'reviewed_loader', '__file__': str(loader)}
            exec(compile(raw, str(loader), 'exec'), scope)
            scope['install'](core, extension, manifest_hash)
            phase = 'backup_pair_binding'
            pair_source = extension / 'ops/continuous/backup/p4_backup_pair.py'
            if pair_source.is_symlink() or not pair_source.resolve().is_relative_to(extension.resolve()):
                raise ValueError()
            raw = pair_source.read_bytes()
            if hashlib.sha256(raw).hexdigest() != pair_hash:
                raise ValueError()
            pair = importlib.import_module('p4_backup_pair')
            exec(compile(raw, str(pair_source), 'exec'), pair.__dict__)
            phase = 'producer_source_binding'
            source = core / 'tools/p4_hosted_backup.py'
            raw = source.read_bytes()
            if hashlib.sha256(raw).hexdigest() != source_hash:
                raise ValueError()
            scope = {'__name__': 'reviewed_backup', '__file__': str(source)}
            exec(compile(raw, str(source), 'exec'), scope)
            from job_quota import QuotaStopped
            phase = 'runtime_input'
            original_run = scope['run']
            original_budget = scope['Budget']
            if scope['pair'] is not pair:
                raise ValueError()
            original_restore = pair.restore
            sources = {}
            for label, root in (('core', core), ('extension', extension)):
                for relative in RESTORE_SOURCES[label]:
                    path = root / relative
                    for filename in (str(path), str(path.resolve())):
                        sources[filename] = label + '/' + relative

            def new_budget(root):
                nonlocal budget
                budget = original_budget(root)
                return budget

            def mark(namespace, name, label):
                original = namespace[name] if isinstance(namespace, dict) else getattr(namespace, name)

                def checked(*args, **kwargs):
                    nonlocal phase
                    phase = label
                    return original(*args, **kwargs)

                if isinstance(namespace, dict):
                    namespace[name] = checked
                else:
                    setattr(namespace, name, checked)

            def mark_restore_step(namespace, name, label):
                original = getattr(namespace, name)

                def checked(*args, **kwargs):
                    nonlocal restore_step
                    try:
                        return original(*args, **kwargs)
                    except Exception:
                        if phase == 'package_restore' and restore_step is None:
                            restore_step = label
                        raise

                setattr(namespace, name, checked)

            def restore(root, manifest, target, required, budget=None):
                nonlocal phase, restore_attempt, restore_step, restore_error
                prior_phase = phase
                name = Path(target).name
                phase = 'package_restore'
                restore_attempt = ('append_confirmation' if name.startswith('verify-')
                                   else RESTORE_ATTEMPTS.get(name, 'unclassified'))
                try:
                    result = original_restore(root, manifest, target, required, budget)
                except Exception as exc:
                    if restore_step is None:
                        restore_step = 'paired_restore'
                    restore_error = restore_failure(exc, sources)
                    raise
                phase = prior_phase
                restore_attempt = restore_step = None
                restore_error = None
                return result

            def run(*args, **kwargs):
                nonlocal phase, reason
                try:
                    result = original_run(*args, **kwargs)
                except Exception as exc:
                    reason = failure_reason(exc, QuotaStopped)
                    if reason in ('producer_occurrence_mismatch', 'producer_run_unconfirmed'):
                        phase = 'producer_occurrence_binding'
                    raise
                phase = 'complete'
                return result

            scope['run'] = run
            scope['Budget'] = new_budget
            for name, label in (
                ('validate', 'runtime_binding'), ('roles', 'public_protection_and_roles'),
                ('metadata', 'run_binding_and_slot'), ('download', 'package_download'),
                ('fetch_source', 'source_pack'), ('migration', 'migration_download'),
                ('validate_migration_bytes', 'package_migration_check'), ('publish', 'publication'),
            ):
                mark(scope, name, label)
            mark(pair, 'append', 'package_build')
            mark(scope['public'], 'check', 'public_review')
            pair.restore = restore
            steps = (
                (pair, 'validate_pair', 'paired_pins'),
                (pair, 'inventory', 'package_inventory'),
                (scope['b'], 'restore_verified', 'stream_history'),
                (pair, 'restore_fence', 'fence_history'),
            )
            for module, name, step in steps:
                mark_restore_step(module, name, step)
            status = scope['cli']([mode])
    except Exception:
        status = 20
    report = {'phase':phase, 'reason':'ok' if status == 0 else reason,
                      'http':getattr(budget, 'http', 0), 'mutations':getattr(budget, 'mutations', 0),
                      'reserved_transfer_bytes':getattr(budget, 'transfer', 0),
                      'restore_attempt': restore_attempt, 'restore_step': restore_step}
    if restore_error is not None:
        report['restore_error'] = restore_error
    print(json.dumps(report, sort_keys=True))
    return status
