"""Report whether the explicitly configured Dennis supports plan-only inversion."""
import json
import tempfile
from pathlib import Path
from backend.dennis_bridge import DennisCLI, DennisError
from ..doctor_types import DoctorIssue, DoctorResult
from ..registry import register_check


def check_dennis(conn, config=None):
    try:
        cli = DennisCLI((config or {}).get('dennis_executable'), timeout=30)
        with tempfile.TemporaryDirectory(prefix='pedro-dennis-doctor-') as directory:
            path = Path(directory) / 'probe.json'
            path.write_text(json.dumps({'schema': 'dennis.generic.plan.v1', 'operations': [], 'metadata': {}}))
            cli.invert(path)
    except (DennisError, OSError, ValueError, KeyError) as exc:
        return DoctorResult('dennis', False, [DoctorIssue('DENNIS_INCOMPATIBLE', 'error',
                            'Configured Dennis cannot validate and invert generic plans',
                            fix_hint='Configure PEDRO_DENNIS_EXECUTABLE with a compatible executable')], {})
    return DoctorResult('dennis', True, [], {'plan_only_inversion': True})


register_check('dennis', check_dennis)
