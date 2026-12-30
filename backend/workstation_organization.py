"""Local copy-proposal preparation; never executes physical operations."""
import json
import os
import tomllib
from importlib.metadata import version as package_version
import uuid
from pathlib import Path

from backend import scan_receipt
from backend import organization_local
from backend.capacity import capacity_report
from backend.consolidate_music import extract_tags, sanitize_for_fs
from backend.dennis_bridge import DennisCLI
from backend.lock_service import acquire_lock, release_lock
from backend.organization_history import build_proposal, create_root_binding, prepare_proposal, publish_before, verify_root_binding, _layout, _read_file, _validate_proposal
from backend.paths import BASE_CONFIG_DIR
from backend.reserved_paths import is_reserved
from backend.reviewed_track import reviewed_track
from backend.workstation_scan import _snapshot
from backend.organization_binding import bind_in_ingestion, inspect_binding, _project
from backend.organization_bridge import verify_projection
from backend.preview_service import build_execution_plan
from backend.consolidate_music import analyze_files
import sqlite3


def _part(value):
    result=sanitize_for_fs(str(value)) if value else 'Unknown'
    return result if result and result not in ('.','..') else 'Unknown'


def _destination(meta, original, layout):
    if meta.get('is_compilation') and layout['separate_compilations']:
        directories=['Compilations',_part(meta.get('album'))]
    else:
        directories=[_part(meta.get(key)) for key in layout['directory_layout'] if key!='compilation']
    fields={'artist':meta.get('artist'),'album':meta.get('album'),'title':meta.get('title') or original.stem,
            'track':meta.get('track'),'year':meta.get('year')}
    value=''.join(_part(fields[x['value']]) if x['type']=='field' else x['value'] for x in layout['filename_layout'])
    name=_part(value)+original.suffix.lower()
    return Path(*directories,name)


def _history_root():
    root=Path(BASE_CONFIG_DIR)/'organization-history'
    root.mkdir(mode=0o700,exist_ok=True)
    info=root.lstat()
    if root.resolve(strict=True)!=root or info.st_uid!=os.geteuid() or info.st_mode & 0o077:
        raise ValueError('UNSAFE_HISTORY_DIRECTORY')
    return root


def _restart_metadata_locked(snapshot, predecessor_run_id):
    from contextlib import closing
    from backend.organization_restart import inspect_predecessor

    if snapshot["mode"] != "existing":
        raise ValueError("RESTART_REQUIRES_EXISTING_CATALOG")

    database = Path(snapshot["database"])

    with closing(sqlite3.connect(
        database.as_uri() + "?mode=ro", uri=True
    )) as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")

        previous = inspect_predecessor(
            conn, predecessor_run_id
        )

        if previous["database_id"] != snapshot["database_identity"]:
            raise ValueError("DATABASE_IDENTITY_CHANGED")

    return {
        key: previous[key]
        for key in (
            "run_id",
            "scan_uuid",
            "proposal_sha256",
            "before_dex_identity",
        )
    }


def _check_active_restart(plan):
    """Require the workstation's current catalog and source."""
    from contextlib import closing
    from backend import db_state, lock_service
    from backend.playlists.resolver import open_catalog_readonly

    lock_service.require_owned("workstation-scan")

    active = db_state.get_active_db()

    if not active:
        raise ValueError("NO_ACTIVE_CATALOG")

    if not isinstance(plan, dict):
        raise ValueError("INVALID_RESTART_PLAN")

    database = plan.get("database")
    paths = plan.get("paths")

    if not isinstance(database, dict) or not isinstance(paths, dict):
        raise ValueError("INVALID_RESTART_PLAN")

    if database.get("mode") != "existing":
        raise ValueError("RESTART_REQUIRES_EXISTING_CATALOG")

    if database.get("db_path") != active:
        raise ValueError("RESTART_CATALOG_CHANGED")

    path = Path(active)

    if path.resolve(strict=True) != path or not path.is_file():
        raise ValueError("UNSAFE_DATABASE_PATH")

    with closing(open_catalog_readonly(active)) as conn:
        row = conn.execute(
            "SELECT source_root FROM pedro_environment WHERE id=1"
        ).fetchone()

        if not row or not row[0] or paths.get("source") != row[0]:
            raise ValueError("RESTART_SOURCE_CHANGED")


def preview(
    plan, *, predecessor_run_id=None,
    require_active_restart=False,
):
    lock=acquire_lock('workstation-scan')
    try:
        predecessor = None

        if require_active_restart:
            if predecessor_run_id is None:
                raise ValueError("PREDECESSOR_REQUIRED")
            _check_active_restart(plan)

        if predecessor_run_id is None:
            snapshot,scan_hash,report=_snapshot(plan)
        else:
            inner = acquire_lock("apply")
            try:
                snapshot,scan_hash,report=_snapshot(plan)
                predecessor = _restart_metadata_locked(
                    snapshot, predecessor_run_id
                )
            finally:
                release_lock(inner)
        if snapshot.get('organization_mode')!='PREPARE_COPY':raise ValueError('INVALID_ORGANIZATION_MODE')
        src=Path(snapshot['source']);dest=Path(snapshot['target']);layout=_layout(plan['layout'])
        records=[];items=[];conflicts=[];seen=set();missing_directories=set()
        for row in snapshot['files']:
            original=Path(row['path'])
            with reviewed_track(original,row) as (path,fd):meta=extract_tags(path)
            rel=_destination(meta,original,layout);target=dest/rel
            if not rel.parts or rel.is_absolute() or '..' in rel.parts or is_reserved(target) or target.resolve(strict=False)!=target:
                raise ValueError('INVALID_DESTINATION')
            if str(target) in seen or os.path.lexists(target):conflicts.append({'source':str(original),'destination':str(target)})
            seen.add(str(target))
            parent=target.parent
            while parent != dest:
                if not parent.exists():missing_directories.add(str(parent))
                parent=parent.parent
            facts={key:row[key] for key in ('sha256','size','device','inode','mtime_ns','ctime_ns')}
            metadata={key:meta.get(key) for key in ('artist','album_artist','album','title','track','year','genre','is_compilation')}
            records.append({'source':str(original.relative_to(src)),'destination':rel.as_posix(),**facts,'metadata':metadata})
            items.append({'source':str(original),'destination':str(target),'size':row['size']})
        if conflicts:return {'status':'blocked','conflicts':conflicts,'operations':items,'recordings':len(items)}
        if not records:raise ValueError('NO_RECORDINGS_TO_ORGANIZE')
        capacity=capacity_report([{'action':'copy','dst_path':x['destination'],'source_precondition':{'size':x['size'],'device':records[i]['device']}} for i,x in enumerate(items)],[str(src),str(dest)])
        if any(x.get('missing_bytes',0)>0 for x in capacity):return {'status':'blocked','conflicts':[],'operations':items,'capacity':capacity,'recordings':len(items)}
        project_file = Path(__file__).resolve().parents[1] / "pyproject.toml"
        if project_file.is_file() and (
            tomllib.loads(project_file.read_text(encoding="utf-8"))
            .get("project", {}).get("name") == "pedro-organiza"
        ):
            version = tomllib.loads(
                project_file.read_text(encoding="utf-8")
            )["project"]["version"]
        else:
            version = package_version("pedro-organiza")
        proposal=build_proposal(str(uuid.uuid4()),snapshot['database_identity'],layout,'COPY',records,application_version=version,root_binding=create_root_binding(src,dest),scan_commitment=scan_hash, predecessor=predecessor)
        identity=prepare_proposal(_history_root(),proposal,DennisCLI())
        return {'status':'ok','mode':'organization-preview','run_id':identity['run_id'],
                'predecessor':predecessor,'proposal_identity':identity['plan_identity'],
                'operations':items,'recordings':len(items),'capacity':capacity,'conflicts':[],
                'directories_to_create':sorted(missing_directories),'metadata_writes':0,'warnings':[]}
    finally:release_lock(lock)



def _verify_binding_locked(
    db, run_id, before, snapshot, proposal, dennis
):
    """Verify persisted binding under existing coordination locks.

    Returns verification evidence only.
    Never grants physical execution authority.
    """
    with sqlite3.connect(db.as_uri()+'?mode=ro',uri=True) as conn:
        inspected=inspect_binding(conn,run_uuid=run_id,before_dex=before['path'],source_root=snapshot['source'],destination_root=snapshot['target'],dennis=dennis)
    result=build_execution_plan(str(db),[snapshot['source'],snapshot['target']],binding_run_uuid=run_id)
    expected_actions=[]
    for op in proposal['operations']:
        before_state=op['preconditions'][0];physical=before_state['physical_identity']
        expected_actions.append({'action':'copy','src_path':str(Path(snapshot['source'])/op['source'][7:]),
            'dst_path':str(Path(snapshot['target'])/op['destination'][12:]),
            'source_precondition':{'device':physical['device'],'inode':physical['inode'],'size':before_state['size'],
            'mtime_ns':op['metadata']['source_mtime_ns'],'sha256':before_state['sha256']}})
    verify_projection({'database':str(db),'actions':expected_actions},result,inspected['database_id'])

    return result, expected_actions, inspected


def approve(
    plan, run_id, approved_identity, explicitly_approved,
    *, require_active_restart=False,
):
    if explicitly_approved is not True:raise ValueError('EXPLICIT_APPROVAL_REQUIRED')
    from backend.db_schema import validate_database_id
    validate_database_id(run_id)
    lock=acquire_lock('workstation-scan')
    try:
        root=_history_root();run=root/run_id
        if run.resolve(strict=True)!=run or not run.is_dir():raise ValueError('INVALID_RUN')
        proposal=json.loads(_read_file(run/'proposal.json'));_validate_proposal(proposal)

        if (
            require_active_restart
            and proposal["metadata"].get("predecessor") is not None
        ):
            _check_active_restart(plan)

        snapshot,current,_=_snapshot(plan)

        if snapshot.get("organization_mode") != "PREPARE_COPY":
            raise ValueError("INVALID_ORGANIZATION_MODE")
        if proposal['metadata']['run_id']!=run_id or proposal['metadata'].get('scan_commitment')!=current:
            raise ValueError('REVIEW_CHANGED')
        verify_root_binding(proposal['metadata'].get('root_binding'),snapshot['source'],snapshot['target'])
        predecessor = proposal["metadata"].get("predecessor")

        if predecessor is not None:
            if snapshot["mode"] != "existing":
                raise ValueError("RESTART_REQUIRES_EXISTING_CATALOG")

            inner = acquire_lock("apply")
            try:
                actual = _restart_metadata_locked(
                    snapshot, predecessor["run_id"]
                )

                if actual != predecessor:
                    raise ValueError("RESTART_PREDECESSOR_CHANGED")
            finally:
                release_lock(inner)

        projected=_project(proposal,snapshot['source'],snapshot['target'])
        def check_capacity():
            operations=[]
            for op,source,destination in projected:
                facts=op['preconditions'][0]
                operations.append({'action':'copy','dst_path':destination,'source_precondition':{'size':facts['size'],'device':facts['physical_identity']['device']}})
            capacity_report(operations,[snapshot['source'],snapshot['target']],enforce=True)
        check_capacity()
        dennis=DennisCLI()
        before=publish_before(root,run_id,approved_identity,True,dennis)
        db=Path(snapshot['database'])
        if snapshot['mode']=='new':
            import tempfile
            fd,name=tempfile.mkstemp(prefix='.pedro-scan-',suffix='.sqlite',dir=db.parent);os.close(fd);scan_db=Path(name)
        else:scan_db=db
        expected={row['path']:row for row in snapshot['files']};holder={}
        def revalidate():
            if _snapshot(plan)[1]!=current:raise ValueError('SOURCE_CHANGED_DURING_SCAN')
        def prepare(conn,scan_uuid):
            check_capacity()
            from contextlib import nullcontext
            from backend.organization_restart import replacing_predecessor

            scope = nullcontext()

            if predecessor is not None:
                scope = replacing_predecessor(
                    conn,
                    predecessor=predecessor["run_id"],
                    replacement=run_id,
                    replacement_scan_uuid=scan_uuid,
                    expected_proposal_sha256=predecessor["proposal_sha256"],
                )

            with scope as previous:
                if predecessor is not None:
                    if any(
                        previous[key] != value
                        for key, value in predecessor.items()
                    ):
                        raise ValueError("RESTART_PREDECESSOR_CHANGED")

                holder['binding']=bind_in_ingestion(conn,scan_uuid=scan_uuid,before_dex=before['path'],
                    proposal_identity=approved_identity,before_dex_identity=before['before_dex_identity'],explicitly_approved=True,
                    source_root=snapshot['source'],destination_root=snapshot['target'],ingested_paths=list(expected),dennis=dennis)
            scan_receipt.prepare(conn,scan_uuid,scan_db,db,approved_identity['sha256']);holder['scan']=scan_uuid
        try:
            analyze_files(src=snapshot['source'],lib=snapshot['target'],db_path=str(scan_db),progress=False,
                with_fingerprint=snapshot['with_fingerprint'],search_covers=False,db_mode='full',create_actions=False,
                precommit_check=revalidate,approved_files=[Path(x) for x in expected],reviewed_rows=expected,prepare_receipt=prepare)
            scan_receipt.finish(holder['scan'],workstation_locked=True)
            apply_lock=acquire_lock('apply')
            try:
                result, expected_actions, inspected = _verify_binding_locked(
                    db, run_id, before, snapshot, proposal, dennis
                )

                if (
                    inspected["run_uuid"] != run_id
                    or inspected["scan_uuid"] != holder["scan"]
                    or inspected["operation_count"] != len(expected_actions)
                ):
                    raise ValueError("LOCAL_BINDING_MISMATCH")

                organization_local.store_verified(
                    BASE_CONFIG_DIR,
                    run_id=run_id,
                    database_id=inspected["database_id"],
                    scan_uuid=inspected["scan_uuid"],
                    database=db,
                    proposal_sha256=approved_identity["sha256"],
                    executor_plan_hash=result["plan_hash"],
                    operation_count=len(expected_actions),
                )
            finally:release_lock(apply_lock)
            return {'status':'ok','mode':'bound','run_id':run_id,'recordings':len(expected_actions),
                    'executor_plan_hash':result['plan_hash'],'execution_authorized':False}
        except Exception as error:
            # A committed catalog or pending receipt is preserved for explicit recovery.
            scan_id=holder.get('scan')
            if scan_id:
                for candidate in (db,scan_db):
                    try:
                        with sqlite3.connect(candidate.as_uri()+'?mode=ro',uri=True) as conn:
                            row=conn.execute('SELECT last_scan_uuid FROM pedro_environment WHERE id=1').fetchone()
                        if row and row[0]==scan_id:
                            return {'status':'incomplete','run_id':run_id,'scan_uuid':scan_id,'execution_authorized':False,'details':str(error)}
                    except (OSError,sqlite3.Error):pass
            raise
    finally:release_lock(lock)
