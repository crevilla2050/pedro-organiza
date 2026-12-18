"""Narrow subprocess boundary for the explicitly configured Dennis executable.

Inversion is declarative; its output is never permission to mutate a file.
"""
import json
import os
import subprocess
import tempfile
from pathlib import Path


class DennisError(RuntimeError):
    pass


class DennisCLI:
    def __init__(self, executable=None, timeout=None):
        configured = executable or os.environ.get('PEDRO_DENNIS_EXECUTABLE')
        if not configured or not Path(configured).is_absolute():
            raise DennisError('Configure an absolute PEDRO_DENNIS_EXECUTABLE path')
        self.executable = str(Path(configured))
        if not Path(self.executable).is_file() or not os.access(self.executable, os.X_OK):
            raise DennisError('Configured Dennis executable is unavailable')
        self.timeout = timeout

    def _run(self, *args, json_result=True, timeout=60):
        try:
            result = subprocess.run([self.executable, *map(str, args)], stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    timeout=self.timeout if self.timeout is not None else timeout, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise DennisError('Dennis is unavailable or timed out') from exc
        if result.returncode:
            raise DennisError('Dennis rejected the request; generate a new supported plan')
        if not json_result:
            return result.stdout
        try:
            body = json.loads(result.stdout)
            if body.get('schema') != 'dennis.cli.result.v1' or body.get('ok') is not True:
                raise ValueError('unexpected result')
            return body
        except (ValueError, AttributeError) as exc:
            raise DennisError('Unsupported Dennis CLI response') from exc

    def validate(self, plan):
        return self._run('generic', 'validate-plan', '--profile', 'legacy-json-v1', plan)

    def invert(self, plan):
        # Dennis replaces the inverse path. Keep that path operation-owned.
        with tempfile.TemporaryDirectory(prefix='pedro-dennis-') as directory:
            source = Path(directory) / 'plan.json'
            source.write_bytes(Path(plan).read_bytes())
            original = self.validate(source)['plan_identity']
            self._run('invert', source, json_result=False, timeout=180)
            inverse = source.with_suffix('.undo.json')
            self.validate(inverse)
            document = json.loads(inverse.read_bytes())
            if document.get('metadata', {}).get('original_plan_identity') != original:
                raise DennisError('Inverse plan identity mismatch')
            return document

    def pack(self, input_path, output_path):
        return self._run('generic', 'pack', input_path, output_path,
                         '--media-type', 'application/json', '--root')

    def extract(self, artifact, output_path):
        return self._run('generic', 'extract', artifact, output_path)


def generic_plan(snapshot):
    """Translate an existing authorized Pedro preview without executing it."""
    plan = snapshot['plan']
    operations = []
    for item in plan['actions']:
        action = item['action']
        kind = ('DELETE' if action == 'delete' and item.get('delete_mode') == 'permanent'
                else 'COPY' if action == 'copy' else 'MOVE')
        if action not in ('move', 'copy', 'archive', 'quarantine', 'delete'):
            raise DennisError('Unsupported action; generate a new plan')
        src, dst = item['src_path'], item.get('dst_path')
        facts = item['source_precondition']
        before = {'path': src, 'presence': 'present', 'object_type': 'file',
                  'sha256': facts['sha256'], 'size': facts['size'],
                  'physical_identity': {'device': facts['device'], 'inode': facts['inode']}}
        op = {'id': str(item['id']), 'type': kind, 'source': src,
              'preconditions': [before], 'postconditions': [],
              'metadata': {'pedro_action_id': item['id'], 'file_id': item['file_id'],
                           'action': action}}
        if kind == 'DELETE':
            op['postconditions'].append({'path': src, 'presence': 'absent'})
        else:
            if not dst:
                raise DennisError('Missing destination; generate a new plan')
            op['destination'] = dst
            op['preconditions'].append({'path': dst, 'presence': 'absent'})
            op['postconditions'].append(before.copy() if kind == 'COPY' else {'path': src, 'presence': 'absent'})
            op['postconditions'].append({'path': dst, 'presence': 'present', 'object_type': 'file',
                                         'sha256': facts['sha256'], 'size': facts['size']})
        operations.append(op)
    return {'schema': 'dennis.generic.plan.v1', 'operations': operations,
            'metadata': {'pedro_plan_hash': snapshot['plan_hash'], 'database': plan['database'], 'database_id': plan['database_id'],
                         'authorized_roots': plan['authorized_roots']}}
