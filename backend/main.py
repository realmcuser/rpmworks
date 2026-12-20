from fastapi import FastAPI, HTTPException, Depends, status, BackgroundTasks
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel, field_validator
from typing import List, Optional
from datetime import datetime, timezone
import asyncio
import threading
import time
import os
import re
import ssl
import shutil
try:
    from croniter import croniter as CronIter
    _CRONITER_AVAILABLE = True
except ImportError:
    _CRONITER_AVAILABLE = False
from sqlalchemy import text, func
from sqlalchemy.orm import Session
from services.ssh_service import SSHService
from services.rpm_works import RPMWorks
from services.deployment_service import DeploymentService
import models
import auth_utils
from database import SessionLocal, engine
from fastapi.staticfiles import StaticFiles

# Initialize Database + run column migrations
models.Base.metadata.create_all(bind=engine)
with engine.connect() as _conn:
    _conn.execute(text("ALTER TABLE repositories ADD COLUMN IF NOT EXISTS repo_type VARCHAR DEFAULT 'ssh'"))
    _conn.execute(text("ALTER TABLE repositories ADD COLUMN IF NOT EXISTS github_repo VARCHAR"))
    _conn.execute(text("ALTER TABLE repositories ADD COLUMN IF NOT EXISTS github_downloads INTEGER DEFAULT 0"))
    _conn.execute(text("ALTER TABLE repositories ALTER COLUMN host DROP NOT NULL"))
    _conn.execute(text("ALTER TABLE repositories ALTER COLUMN username DROP NOT NULL"))
    _conn.execute(text("ALTER TABLE build_configs ADD COLUMN IF NOT EXISTS inject_changelog BOOLEAN DEFAULT FALSE"))
    _conn.execute(text("ALTER TABLE builds ADD COLUMN IF NOT EXISTS changelog_message TEXT"))
    _conn.execute(text("ALTER TABLE builds ADD COLUMN IF NOT EXISTS build_evr VARCHAR"))
    _conn.execute(text("ALTER TABLE builds ADD COLUMN IF NOT EXISTS triggered_by VARCHAR"))
    _conn.execute(text("ALTER TABLE builds ADD COLUMN IF NOT EXISTS trigger_group_id INTEGER"))
    _conn.execute(text("ALTER TABLE projects ADD COLUMN IF NOT EXISTS project_group_id INTEGER REFERENCES project_groups(id) ON DELETE SET NULL"))
    _conn.execute(text("ALTER TABLE projects ADD COLUMN IF NOT EXISTS group_order INTEGER NOT NULL DEFAULT 0"))
    _conn.execute(text("ALTER TABLE project_groups ADD COLUMN IF NOT EXISTS sort_order INTEGER NOT NULL DEFAULT 0"))
    _conn.execute(text("ALTER TABLE source_configs ADD COLUMN IF NOT EXISTS post_build_script TEXT"))
    _conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS auth_source VARCHAR NOT NULL DEFAULT 'local'"))
    _conn.execute(text("ALTER TABLE projects ADD COLUMN IF NOT EXISTS cron_schedule VARCHAR"))
    _conn.execute(text("ALTER TABLE projects ADD COLUMN IF NOT EXISTS cron_last_run TIMESTAMPTZ"))
    _conn.execute(text("ALTER TABLE projects ADD COLUMN IF NOT EXISTS max_build_minutes INTEGER NOT NULL DEFAULT 15"))
    _conn.execute(text("ALTER TABLE source_configs ADD COLUMN IF NOT EXISTS build_env JSON"))
    _conn.execute(text("UPDATE source_configs SET build_env = '{}' WHERE build_env IS NULL"))
    _conn.execute(text("""
        CREATE TABLE IF NOT EXISTS project_group_memberships (
            project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            group_id   INTEGER NOT NULL REFERENCES project_groups(id) ON DELETE CASCADE,
            group_order INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (project_id, group_id)
        )
    """))
    _conn.execute(text("""
        INSERT INTO project_group_memberships (project_id, group_id, group_order)
        SELECT id, project_group_id, group_order
        FROM projects
        WHERE project_group_id IS NOT NULL
        ON CONFLICT DO NOTHING
    """))
    _conn.execute(text("""
        CREATE TABLE IF NOT EXISTS release_groups (
            id SERIAL PRIMARY KEY,
            name VARCHAR NOT NULL UNIQUE,
            bundle_package_name VARCHAR NOT NULL,
            anchor_project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE RESTRICT,
            devel_repository_id INTEGER NOT NULL REFERENCES repositories(id) ON DELETE RESTRICT,
            stable_repository_id INTEGER NOT NULL REFERENCES repositories(id) ON DELETE RESTRICT,
            target_distribution_id VARCHAR NOT NULL REFERENCES distributions(id) ON DELETE RESTRICT
        )
    """))
    _conn.execute(text("""
        CREATE TABLE IF NOT EXISTS release_group_members (
            release_group_id INTEGER NOT NULL REFERENCES release_groups(id) ON DELETE CASCADE,
            project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            PRIMARY KEY (release_group_id, project_id)
        )
    """))
    _conn.execute(text("""
        CREATE TABLE IF NOT EXISTS releases (
            id SERIAL PRIMARY KEY,
            release_group_id INTEGER NOT NULL REFERENCES release_groups(id) ON DELETE CASCADE,
            version VARCHAR NOT NULL,
            release_str VARCHAR NOT NULL,
            channel VARCHAR NOT NULL DEFAULT 'devel',
            bundle_rpm_filename VARCHAR,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            created_by_user_id INTEGER REFERENCES users(id),
            promoted_at TIMESTAMPTZ,
            promoted_by_user_id INTEGER REFERENCES users(id)
        )
    """))
    _conn.execute(text("""
        CREATE TABLE IF NOT EXISTS release_builds (
            id SERIAL PRIMARY KEY,
            release_id INTEGER NOT NULL REFERENCES releases(id) ON DELETE CASCADE,
            project_id INTEGER NOT NULL REFERENCES projects(id),
            build_id INTEGER NOT NULL REFERENCES builds(id),
            rpm_evr VARCHAR NOT NULL,
            rpm_filenames JSONB NOT NULL
        )
    """))
    _conn.execute(text("""
        CREATE TABLE IF NOT EXISTS release_events (
            id SERIAL PRIMARY KEY,
            release_id INTEGER NOT NULL REFERENCES releases(id) ON DELETE CASCADE,
            action VARCHAR NOT NULL,
            user_id INTEGER REFERENCES users(id),
            timestamp TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            detail JSONB
        )
    """))
    _conn.commit()

# Backfill: build_evr used to be derived from build_config.version with a hardcoded
# '1.0.0' fallback, so projects with Version only in the spec got a wrong EVR.
# Re-derive it from the built RPM filenames (idempotent — only touches mismatches).
from services.rpm_works import evr_from_rpm_files as _evr_from_rpm_files
with SessionLocal() as _db:
    for _b in _db.query(models.Build).filter(models.Build.status == "success", models.Build.rpm_files.isnot(None)).all():
        _proj = _b.project
        _expected = (_proj.build_config.rpm_name if _proj and _proj.build_config else None) or (_proj.name if _proj else None)
        # Filenames only (no header read) to keep startup fast
        _evr = _evr_from_rpm_files([os.path.basename(f) for f in (_b.rpm_files or [])], _expected)
        if _evr and _evr != _b.build_evr:
            print(f"[migration] build {_b.id}: build_evr {_b.build_evr!r} -> {_evr!r}", flush=True)
            _b.build_evr = _evr
    _db.commit()

def _ldap_authenticate(username: str, password: str, cfg: models.LdapSettings) -> Optional[dict]:
    """Bind to LDAP and return {is_admin: bool} on success, None on failure."""
    try:
        from ldap3 import Server, Connection, ALL, SUBTREE, Tls
        tls_config = Tls(validate=ssl.CERT_NONE) if not cfg.tls_verify else None
        server = Server(cfg.server_url, tls=tls_config, get_info=ALL, connect_timeout=5)

        if cfg.bind_dn_template:
            user_bind_dn = cfg.bind_dn_template.replace("{username}", username)
        else:
            user_bind_dn = f"{cfg.user_attr}={username},{cfg.base_dn}"

        try:
            conn = Connection(server, user=user_bind_dn, password=password, auto_bind=True)
        except Exception as e:
            print(f"[LDAP] bind failed for user_bind_dn='{user_bind_dn}': {e}", flush=True)
            return None

        is_admin = False
        if cfg.required_group_dn or cfg.admin_group_dn:
            # Use the service account for the group lookup if configured — the
            # logged-in user's own bind often lacks permission to read memberOf.
            search_conn = conn
            if cfg.bind_dn and cfg.bind_password:
                try:
                    search_conn = Connection(server, user=cfg.bind_dn, password=cfg.bind_password, auto_bind=True)
                except Exception as e:
                    print(f"[LDAP] service account bind failed for '{cfg.bind_dn}': {e}", flush=True)
                    conn.unbind()
                    return None

            search_conn.search(
                search_base=cfg.base_dn,
                search_filter=f"({cfg.user_attr}={username})",
                search_scope=SUBTREE,
                attributes=["memberOf"],
            )
            if not search_conn.entries:
                print(f"[LDAP] group lookup found no entry for '{username}' under base_dn='{cfg.base_dn}'", flush=True)
                if search_conn is not conn:
                    search_conn.unbind()
                conn.unbind()
                return None
            entry = search_conn.entries[0]
            member_of = [m.lower() for m in (entry.memberOf.values if entry.memberOf else [])]
            if search_conn is not conn:
                search_conn.unbind()

            if cfg.required_group_dn and cfg.required_group_dn.lower() not in member_of:
                print(f"[LDAP] user '{username}' is not a member of required_group_dn='{cfg.required_group_dn}' (memberOf={member_of})", flush=True)
                conn.unbind()
                return None
            if cfg.admin_group_dn:
                is_admin = cfg.admin_group_dn.lower() in member_of

        conn.unbind()
        return {"is_admin": is_admin}
    except Exception as e:
        print(f"[LDAP] authentication error for user '{username}': {e}", flush=True)
        return None


def _ldap_test_connection(server_url: str, bind_dn: Optional[str], bind_password: Optional[str], tls_verify: bool) -> dict:
    """Test LDAP server reachability. Returns {success, message}."""
    try:
        from ldap3 import Server, Connection, ALL, Tls
        tls_config = Tls(validate=ssl.CERT_NONE) if not tls_verify else None
        server = Server(server_url, tls=tls_config, get_info=ALL, connect_timeout=5)
        if bind_dn and bind_password:
            conn = Connection(server, user=bind_dn, password=bind_password, auto_bind=True)
            msg = f"Connected and authenticated as {bind_dn}"
        else:
            conn = Connection(server, auto_bind=True)
            msg = "Connected to LDAP server (anonymous bind)"
        conn.unbind()
        return {"success": True, "message": msg}
    except Exception as e:
        return {"success": False, "message": str(e)}


app = FastAPI(title="RPM Works API")

# Maps build_id → threading.Event; set the event to cancel that build
_cancel_events: dict = {}

@app.on_event("startup")
async def startup_event():
    # Mark any builds left as "running" from a previous crash/reboot as failed
    db = SessionLocal()
    try:
        stuck_builds = db.query(models.Build).filter(models.Build.status == "running").all()
        if stuck_builds:
            print(f"Startup: marking {len(stuck_builds)} stuck running build(s) as failed (server was restarted mid-build)")
            for b in stuck_builds:
                b.status = "failed"
                if b.build_log:
                    b.build_log += "\n[Server restarted — build aborted]"
                else:
                    b.build_log = "[Server restarted — build aborted]"
        stuck_projects = db.query(models.Project).filter(models.Project.status == "running").all()
        for project in stuck_projects:
            latest = db.query(models.Build).filter(
                models.Build.project_id == project.id
            ).order_by(models.Build.id.desc()).first()
            project.status = latest.status if latest else "idle"
        db.commit()
    finally:
        db.close()
    asyncio.create_task(_cron_scheduler_loop())

# Configure CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://localhost:3000"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Dependency
def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="api/token")

async def get_current_user(token: str = Depends(oauth2_scheme), db: Session = Depends(get_db)):
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        payload = auth_utils.jwt.decode(token, auth_utils.SECRET_KEY, algorithms=[auth_utils.ALGORITHM])
        username: str = payload.get("sub")
        if username is None:
            raise credentials_exception
    except auth_utils.JWTError:
        raise credentials_exception
    
    user = db.query(models.User).filter(models.User.username == username).first()
    if user is None:
        raise credentials_exception
    return user

async def get_current_admin(current_user: models.User = Depends(get_current_user)):
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")
    return current_user

def get_system_setting(db: Session, key: str, default: str = None) -> str:
    setting = db.query(models.SystemSettings).filter(models.SystemSettings.key == key).first()
    return setting.value if setting else default

def check_project_access(project: models.Project, user: models.User) -> bool:
    """All authenticated users can access all projects. Deletion is restricted separately to admins."""
    return True

def set_system_setting(db: Session, key: str, value: str):
    setting = db.query(models.SystemSettings).filter(models.SystemSettings.key == key).first()
    if setting:
        setting.value = value
    else:
        setting = models.SystemSettings(key=key, value=value)
        db.add(setting)
    db.commit()

# Pydantic Models (Schemas)
class Token(BaseModel):
    access_token: str
    token_type: str

class UserCreate(BaseModel):
    username: str
    password: str

class User(BaseModel):
    id: int
    username: str
    is_active: bool
    role: str
    auth_source: str = "local"

    class Config:
        from_attributes = True


class LdapSettingsSchema(BaseModel):
    enabled: bool = False
    server_url: Optional[str] = None
    base_dn: Optional[str] = None
    user_attr: str = "uid"
    bind_dn_template: Optional[str] = None
    bind_dn: Optional[str] = None
    bind_password: Optional[str] = None
    required_group_dn: Optional[str] = None
    admin_group_dn: Optional[str] = None
    tls_verify: bool = True


class LdapTestRequest(BaseModel):
    server_url: str
    bind_dn: Optional[str] = None
    bind_password: Optional[str] = None
    tls_verify: bool = True

class UserUpdate(BaseModel):
    is_active: Optional[bool] = None
    role: Optional[str] = None

class SystemSettingsResponse(BaseModel):
    allow_registration: bool

class ProjectBase(BaseModel):
    name: str
    description: Optional[str] = None
    max_builds: int = 10
    max_build_minutes: int = 15

class ProjectUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    max_builds: Optional[int] = None
    max_build_minutes: Optional[int] = None
    notes: Optional[str] = None
    project_group_id: Optional[int] = None
    cron_schedule: Optional[str] = None

class ProjectCreate(ProjectBase):
    host: str
    username: str
    path: str
    password: Optional[str] = None
    ssh_key: Optional[str] = None

class Project(ProjectBase):
    id: int
    status: str
    last_build: Optional[str] = None
    created_at: Optional[datetime] = None
    max_builds: int = 10
    max_build_minutes: int = 15
    notes: Optional[str] = None
    user_id: Optional[int] = None
    project_group_id: Optional[int] = None
    group_order: int = 0
    cron_schedule: Optional[str] = None
    log_tail: Optional[str] = None
    last_build_id: Optional[int] = None
    group_ids: List[int] = []

    class Config:
        from_attributes = True

class BuildConfig(BaseModel):
    spec_template: Optional[str] = None
    version: Optional[str] = None
    release: Optional[str] = None
    build_arch: str = "x86_64"
    target_distros: List[str] = []
    build_requires: Optional[List[str]] = None
    auto_increment_release: bool = False
    file_mappings: List[dict] = [] # List of mapping objects

    rpm_name: Optional[str] = None

    use_extra_name_vars: bool = False
    timestamp_format: str = "%y%m%d%H%M"
    extra_vars_target: str = "name"

    # Raw spec mode - use spec as-is without auto-injection
    use_raw_spec: bool = False

    # Inject managed %changelog in raw mode
    inject_changelog: bool = False

    class Config:
        from_attributes = True

class SourceConfig(BaseModel):
    host: str
    username: str
    path: str
    ssh_key_path: Optional[str] = None
    include_patterns: List[str] = []
    exclude_patterns: List[str] = []
    pre_fetch_script: Optional[str] = None
    post_build_script: Optional[str] = None
    remote_command: Optional[str] = None
    build_env: dict = {}

    @field_validator('build_env', mode='before')
    @classmethod
    def coerce_none_to_empty(cls, v):
        return v if v is not None else {}

    class Config:
        from_attributes = True

class Build(BaseModel):
    id: int
    build_number: int
    version: Optional[str]
    status: str
    target_distro: Optional[str] = None
    started_at: Optional[str]
    completed_at: Optional[str]
    build_log: Optional[str] = None
    rpm_files: Optional[List[str]] = None
    triggered_by: Optional[str] = None
    trigger_group_id: Optional[int] = None

    class Config:
        from_attributes = True

class ProjectDetail(Project):
    source_config: Optional[SourceConfig] = None
    build_config: Optional[BuildConfig] = None
    builds: List[Build] = []

class ConnectionRequest(BaseModel):
    host: str
    username: str
    password: Optional[str] = None
    path: Optional[str] = "."
    ssh_key: Optional[str] = None

_BUILD_ENV_KEY_RE = re.compile(r'^[A-Z][A-Z0-9_]*$')

def _validate_build_env(env: dict):
    for k, v in env.items():
        if v is None:
            continue  # null = delete key, no validation needed
        if not _BUILD_ENV_KEY_RE.match(k):
            raise HTTPException(status_code=422, detail=f"build_env key '{k}' is invalid — must match [A-Z][A-Z0-9_]* (uppercase letters, digits, underscores; must start with a letter)")
        if k.startswith('RPMWORKS_'):
            raise HTTPException(status_code=422, detail=f"build_env key '{k}' is reserved — keys may not start with RPMWORKS_")

class SourceConfigUpdate(BaseModel):
    # Connection settings (editable)
    host: Optional[str] = None
    username: Optional[str] = None
    password: Optional[str] = None
    ssh_key_path: Optional[str] = None
    path: Optional[str] = None
    # File selection
    include_patterns: Optional[List[str]] = None
    exclude_patterns: Optional[List[str]] = None
    pre_fetch_script: Optional[str] = None
    post_build_script: Optional[str] = None
    remote_command: Optional[str] = None
    # Project-level env vars — omit to leave unchanged; {} to clear all;
    # {"KEY": null} to delete a single key; {"KEY": "value"} to set/update
    build_env: Optional[dict] = None

class BrowseRequest(BaseModel):
    path: str

class BuildRequest(BaseModel):
    project_id: int
    changelog_message: Optional[str] = None

class BuildArtifact(BaseModel):
    id: int
    project_id: int
    project_name: str
    version: Optional[str]
    target_distro: Optional[str] = None
    completed_at: Optional[str]
    rpm_files: List[str]

    class Config:
        from_attributes = True

class RepositoryPathSchema(BaseModel):
    distribution_id: str
    base_path: str

class RepositoryCreate(BaseModel):
    name: str
    repo_type: str = "ssh"          # "ssh" or "github_releases"
    host: Optional[str] = None
    username: Optional[str] = None
    password: Optional[str] = None
    ssh_key_path: Optional[str] = None
    paths: List[RepositoryPathSchema] = []
    description: Optional[str] = None
    github_repo: Optional[str] = None   # e.g. "realmcuser/cockpit-nspawn"

class RepositoryResponse(BaseModel):
    id: int
    name: str
    repo_type: str = "ssh"
    host: Optional[str] = None
    username: Optional[str] = None
    password: Optional[str] = None
    ssh_key_path: Optional[str] = None
    paths: List[RepositoryPathSchema] = []
    description: Optional[str] = None
    github_repo: Optional[str] = None
    github_downloads: int = 0
    class Config:
        from_attributes = True

class DeploymentTargetCreate(BaseModel):
    repository_id: int
    auto_publish: bool = False
    run_createrepo: bool = False
    custom_path: Optional[str] = None

class DeploymentTargetResponse(DeploymentTargetCreate):
    id: int
    repository_name: str
    repo_type: str = "ssh"
    class Config:
        from_attributes = True

class DistributionBase(BaseModel):
    id: str
    name: str
    dist_suffix: Optional[str] = None

class Distribution(DistributionBase):
    class Config:
        from_attributes = True

class ProjectGroupBase(BaseModel):
    name: str

class ProjectGroup(ProjectGroupBase):
    id: int
    sort_order: int = 0

    class Config:
        from_attributes = True

# API Routes

@app.get("/api/info/distributions", response_model=List[Distribution])
async def get_distributions(db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    distros = db.query(models.Distribution).all()
    # If empty, maybe seed default? For now, assume migration seeded it.
    return distros

# Repository Endpoints
def _repo_to_response(repo):
    return RepositoryResponse(
        id=repo.id,
        name=repo.name,
        repo_type=getattr(repo, 'repo_type', 'ssh') or 'ssh',
        host=repo.host,
        username=repo.username,
        password="********" if repo.password else None,
        ssh_key_path=repo.ssh_key_path,
        description=repo.description,
        github_repo=getattr(repo, 'github_repo', None),
        github_downloads=getattr(repo, 'github_downloads', 0) or 0,
        paths=[RepositoryPathSchema(distribution_id=p.distribution_id, base_path=p.base_path) for p in repo.paths]
    )

@app.get("/api/repositories", response_model=List[RepositoryResponse])
async def get_repositories(db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    repos = db.query(models.Repository).all()
    return [_repo_to_response(r) for r in repos]

@app.post("/api/repositories", response_model=RepositoryResponse)
async def create_repository(repo: RepositoryCreate, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    db_repo = models.Repository(
        name=repo.name,
        repo_type=repo.repo_type,
        host=repo.host,
        username=repo.username,
        password=repo.password,
        ssh_key_path=repo.ssh_key_path,
        description=repo.description,
        github_repo=repo.github_repo,
    )
    db.add(db_repo)
    db.commit()
    db.refresh(db_repo)

    for p in repo.paths:
        db_path = models.RepositoryPath(
            repository_id=db_repo.id,
            distribution_id=p.distribution_id,
            base_path=p.base_path
        )
        db.add(db_path)
    db.commit()
    db.refresh(db_repo)
    return _repo_to_response(db_repo)

@app.put("/api/repositories/{repo_id}", response_model=RepositoryResponse)
async def update_repository(repo_id: int, repo_data: RepositoryCreate, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    repo = db.query(models.Repository).filter(models.Repository.id == repo_id).first()
    if not repo:
        raise HTTPException(status_code=404, detail="Repository not found")
    repo.name = repo_data.name
    repo.repo_type = repo_data.repo_type
    repo.host = repo_data.host
    repo.username = repo_data.username
    if repo_data.password is None:
        repo.password = None  # explicit clear (e.g. switching to key auth)
    elif repo_data.password not in ("", "********"):
        repo.password = repo_data.password
    repo.ssh_key_path = repo_data.ssh_key_path
    repo.description = repo_data.description
    repo.github_repo = repo_data.github_repo

    # Replace paths
    db.query(models.RepositoryPath).filter(models.RepositoryPath.repository_id == repo_id).delete()
    for p in repo_data.paths:
        db_path = models.RepositoryPath(
            repository_id=repo_id,
            distribution_id=p.distribution_id,
            base_path=p.base_path
        )
        db.add(db_path)

    db.commit()
    db.refresh(repo)
    return _repo_to_response(repo)

@app.delete("/api/repositories/{repo_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_repository(repo_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    repo = db.query(models.Repository).filter(models.Repository.id == repo_id).first()
    if not repo:
        raise HTTPException(status_code=404, detail="Repository not found")
    db.delete(repo)
    db.commit()
    return None

# Deployment Target Endpoints
@app.get("/api/projects/{project_id}/targets", response_model=List[DeploymentTargetResponse])
async def get_project_targets(project_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    project = db.query(models.Project).filter(models.Project.id == project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    if not check_project_access(project, current_user):
        raise HTTPException(status_code=403, detail="Access denied")

    targets = db.query(models.DeploymentTarget).filter(models.DeploymentTarget.project_id == project_id).all()
    # Manually map to include repo name
    response = []
    for t in targets:
        response.append(DeploymentTargetResponse(
            id=t.id,
            repository_id=t.repository_id,
            repository_name=t.repository.name,
            repo_type=getattr(t.repository, 'repo_type', 'ssh') or 'ssh',
            auto_publish=bool(t.auto_publish),
            run_createrepo=bool(t.run_createrepo),
            custom_path=t.custom_path
        ))
    return response

@app.post("/api/projects/{project_id}/targets", response_model=DeploymentTargetResponse)
async def create_project_target(project_id: int, target: DeploymentTargetCreate, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    project = db.query(models.Project).filter(models.Project.id == project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    if not check_project_access(project, current_user):
        raise HTTPException(status_code=403, detail="Access denied")

    # Check if exists
    existing = db.query(models.DeploymentTarget).filter(
        models.DeploymentTarget.project_id == project_id,
        models.DeploymentTarget.repository_id == target.repository_id
    ).first()
    
    if existing:
        raise HTTPException(status_code=400, detail="Target already exists for this project")
        
    db_target = models.DeploymentTarget(
        project_id=project_id,
        repository_id=target.repository_id,
        auto_publish=target.auto_publish,
        run_createrepo=target.run_createrepo,
        custom_path=target.custom_path
    )
    db.add(db_target)
    db.commit()
    db.refresh(db_target)
    
    return DeploymentTargetResponse(
        id=db_target.id,
        repository_id=db_target.repository_id,
        repository_name=db_target.repository.name,
        repo_type=getattr(db_target.repository, 'repo_type', 'ssh') or 'ssh',
        auto_publish=bool(db_target.auto_publish),
        run_createrepo=bool(db_target.run_createrepo),
        custom_path=db_target.custom_path
    )

@app.delete("/api/projects/{project_id}/targets/{target_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_project_target(project_id: int, target_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    project = db.query(models.Project).filter(models.Project.id == project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    if not check_project_access(project, current_user):
        raise HTTPException(status_code=403, detail="Access denied")

    target = db.query(models.DeploymentTarget).filter(models.DeploymentTarget.id == target_id).first()
    if not target:
        raise HTTPException(status_code=404, detail="Target not found")
    db.delete(target)
    db.commit()
    return None

class DeployRequest(BaseModel):
    target_id: int

class DeploymentResponse(BaseModel):
    id: int
    build_id: int
    repository_id: int
    repository_name: str
    status: str
    deployed_at: str
    log: Optional[str]
    
    class Config:
        from_attributes = True

@app.get("/api/projects/{project_id}/deployments", response_model=List[DeploymentResponse])
async def get_project_deployments(project_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    project = db.query(models.Project).filter(models.Project.id == project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    if not check_project_access(project, current_user):
        raise HTTPException(status_code=403, detail="Access denied")

    deployments = db.query(models.Deployment).join(models.Build).filter(
        models.Build.project_id == project_id
    ).order_by(models.Deployment.id.desc()).all()
    
    return [
        DeploymentResponse(
            id=d.id,
            build_id=d.build_id,
            repository_id=d.repository_id,
            repository_name=d.repository.name,
            status=d.status,
            deployed_at=d.deployed_at,
            log=d.log
        ) for d in deployments
    ]

@app.post("/api/projects/{project_id}/deploy/{build_id}")
async def deploy_build(project_id: int, build_id: int, req: DeployRequest, background_tasks: BackgroundTasks, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    project = db.query(models.Project).filter(models.Project.id == project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    if not check_project_access(project, current_user):
        raise HTTPException(status_code=403, detail="Access denied")

    target = db.query(models.DeploymentTarget).filter(models.DeploymentTarget.id == req.target_id).first()
    if not target:
        raise HTTPException(status_code=404, detail="Deployment target not found")
        
    # Create deployment record
    deployment = models.Deployment(
        build_id=build_id,
        repository_id=target.repository_id,
        status="running",
        deployed_at=time.strftime("%Y-%m-%d %H:%M:%S")
    )
    db.add(deployment)
    db.commit()
    db.refresh(deployment)
    
    # Determine override_base_path from build's target_distro
    build = db.query(models.Build).filter(models.Build.id == build_id).first()
    override_base_path = None
    if build and build.target_distro:
        repo_path = db.query(models.RepositoryPath).filter(
            models.RepositoryPath.repository_id == target.repository_id,
            models.RepositoryPath.distribution_id == build.target_distro
        ).first()
        if repo_path:
            override_base_path = repo_path.base_path

    # Run in background
    def run_deployment(deployment_id, build_id, repo_id, run_createrepo, custom_path, override_base_path):
        db = SessionLocal()
        try:
            service = DeploymentService(db)
            success, log = service.deploy_build(build_id, repo_id, run_createrepo, custom_path, override_base_path=override_base_path)

            d = db.query(models.Deployment).filter(models.Deployment.id == deployment_id).first()
            if d:
                d.status = "success" if success else "failed"
                d.log = log
                db.commit()
        except Exception as e:
            print(f"Deployment task failed: {e}")
        finally:
            db.close()

    background_tasks.add_task(
        run_deployment,
        deployment.id,
        build_id,
        target.repository_id,
        bool(target.run_createrepo),
        target.custom_path,
        override_base_path
    )

    return {"message": "Deployment started", "deployment_id": deployment.id}

@app.get("/api/artifacts", response_model=List[BuildArtifact])
async def get_all_artifacts(db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    builds = db.query(models.Build).join(models.Project).filter(
        models.Build.status == 'success',
        models.Build.rpm_files.isnot(None)
    ).order_by(models.Build.completed_at.desc()).all()
    
    artifacts = []
    for b in builds:
        if not b.rpm_files: continue
        
        artifacts.append(BuildArtifact(
            id=b.id,
            project_id=b.project_id,
            project_name=b.project.name,
            version=b.version,
            target_distro=b.target_distro,
            completed_at=b.completed_at,
            rpm_files=b.rpm_files
        ))
        
    return artifacts

@app.post("/api/info/distributions", response_model=Distribution)
async def create_distribution(distro: DistributionBase, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    db_distro = db.query(models.Distribution).filter(models.Distribution.id == distro.id).first()
    if db_distro:
        raise HTTPException(status_code=400, detail="Distribution ID already exists")
    
    db_distro = models.Distribution(id=distro.id, name=distro.name, dist_suffix=distro.dist_suffix)
    db.add(db_distro)
    db.commit()
    db.refresh(db_distro)
    return db_distro

@app.delete("/api/info/distributions/{distro_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_distribution(distro_id: str, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    db_distro = db.query(models.Distribution).filter(models.Distribution.id == distro_id).first()
    if not db_distro:
        raise HTTPException(status_code=404, detail="Distribution not found")

    db.delete(db_distro)
    db.commit()

# Project Group Endpoints

@app.get("/api/project-groups", response_model=List[ProjectGroup])
async def get_project_groups(db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    return db.query(models.ProjectGroup).order_by(models.ProjectGroup.sort_order.asc(), models.ProjectGroup.id.asc()).all()

@app.post("/api/project-groups", response_model=ProjectGroup)
async def create_project_group(group: ProjectGroupBase, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_admin)):
    existing = db.query(models.ProjectGroup).filter(models.ProjectGroup.name == group.name).first()
    if existing:
        raise HTTPException(status_code=400, detail="Group name already exists")

    max_order = db.query(func.max(models.ProjectGroup.sort_order)).scalar() or 0
    db_group = models.ProjectGroup(name=group.name, sort_order=max_order + 1)
    db.add(db_group)
    db.commit()
    db.refresh(db_group)
    return db_group

class ProjectGroupReorderRequest(BaseModel):
    group_ids: List[int]

@app.put("/api/project-groups/reorder", status_code=status.HTTP_204_NO_CONTENT)
async def reorder_project_groups(reorder: ProjectGroupReorderRequest, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_admin)):
    for idx, gid in enumerate(reorder.group_ids):
        db.query(models.ProjectGroup).filter(models.ProjectGroup.id == gid).update({"sort_order": idx})
    db.commit()

@app.put("/api/project-groups/{group_id}", response_model=ProjectGroup)
async def rename_project_group(group_id: int, group: ProjectGroupBase, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_admin)):
    db_group = db.query(models.ProjectGroup).filter(models.ProjectGroup.id == group_id).first()
    if not db_group:
        raise HTTPException(status_code=404, detail="Group not found")

    if group.name != db_group.name:
        existing = db.query(models.ProjectGroup).filter(models.ProjectGroup.name == group.name).first()
        if existing:
            raise HTTPException(status_code=400, detail="Group name already exists")

    db_group.name = group.name
    db.commit()
    db.refresh(db_group)
    return db_group

@app.delete("/api/project-groups/{group_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_project_group(group_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_admin)):
    db_group = db.query(models.ProjectGroup).filter(models.ProjectGroup.id == group_id).first()
    if not db_group:
        raise HTTPException(status_code=404, detail="Group not found")

    db.delete(db_group)
    db.commit()
    return None

class ProjectReorderRequest(BaseModel):
    project_ids: List[int]

@app.put("/api/projects/reorder", status_code=status.HTTP_204_NO_CONTENT)
async def reorder_projects(reorder: ProjectReorderRequest, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_admin)):
    for idx, pid in enumerate(reorder.project_ids):
        db.query(models.Project).filter(models.Project.id == pid).update({"group_order": idx})
    db.commit()


# ── Release Groups ──────────────────────────────────────────────────────────

class ReleaseGroupCreate(BaseModel):
    name: str
    bundle_package_name: str
    anchor_project_id: int
    devel_repository_id: int
    stable_repository_id: int
    target_distribution_id: str
    member_project_ids: List[int] = []

class ReleaseGroupUpdate(BaseModel):
    name: Optional[str] = None
    bundle_package_name: Optional[str] = None
    anchor_project_id: Optional[int] = None
    devel_repository_id: Optional[int] = None
    stable_repository_id: Optional[int] = None
    target_distribution_id: Optional[str] = None
    member_project_ids: Optional[List[int]] = None

class ReleaseGroupMemberSchema(BaseModel):
    project_id: int
    project_name: str
    class Config:
        from_attributes = True

class ReleaseGroupSchema(BaseModel):
    id: int
    name: str
    bundle_package_name: str
    anchor_project_id: int
    devel_repository_id: int
    stable_repository_id: int
    target_distribution_id: str
    members: List[ReleaseGroupMemberSchema] = []
    class Config:
        from_attributes = True

class ReleaseBuildSchema(BaseModel):
    id: int
    project_id: int
    project_name: str
    build_id: int
    rpm_evr: str
    rpm_filenames: List[str]
    class Config:
        from_attributes = True

class ReleaseEventSchema(BaseModel):
    id: int
    action: str
    username: Optional[str] = None
    timestamp: Optional[datetime] = None
    detail: Optional[dict] = None
    class Config:
        from_attributes = True

class ReleaseSchema(BaseModel):
    id: int
    release_group_id: int
    version: str
    release_str: str
    channel: str
    bundle_rpm_filename: Optional[str] = None
    created_at: Optional[datetime] = None
    created_by_username: Optional[str] = None
    promoted_at: Optional[datetime] = None
    promoted_by_username: Optional[str] = None
    locked_builds: List[ReleaseBuildSchema] = []
    events: List[ReleaseEventSchema] = []
    class Config:
        from_attributes = True

class CreateReleaseRequest(BaseModel):
    build_ids: dict = {}         # {str(project_id): int | None}
    changelog_message: Optional[str] = None

_RPM_NAME_RE = re.compile(r'^[a-zA-Z0-9._-]+$')


def _serialize_release(r: models.Release) -> ReleaseSchema:
    locked = []
    for rb in r.locked_builds:
        locked.append(ReleaseBuildSchema(
            id=rb.id,
            project_id=rb.project_id,
            project_name=rb.project.name if rb.project else str(rb.project_id),
            build_id=rb.build_id,
            rpm_evr=rb.rpm_evr,
            rpm_filenames=rb.rpm_filenames or [],
        ))
    events = []
    for ev in r.events:
        events.append(ReleaseEventSchema(
            id=ev.id,
            action=ev.action,
            username=ev.user.username if ev.user else None,
            timestamp=ev.timestamp,
            detail=ev.detail,
        ))
    return ReleaseSchema(
        id=r.id,
        release_group_id=r.release_group_id,
        version=r.version,
        release_str=r.release_str,
        channel=r.channel,
        bundle_rpm_filename=r.bundle_rpm_filename,
        created_at=r.created_at,
        created_by_username=r.created_by.username if r.created_by else None,
        promoted_at=r.promoted_at,
        promoted_by_username=r.promoted_by.username if r.promoted_by else None,
        locked_builds=locked,
        events=events,
    )


def _serialize_group(g: models.ReleaseGroup) -> ReleaseGroupSchema:
    members = [
        ReleaseGroupMemberSchema(
            project_id=m.project_id,
            project_name=m.project.name if m.project else str(m.project_id),
        )
        for m in g.members
    ]
    return ReleaseGroupSchema(
        id=g.id,
        name=g.name,
        bundle_package_name=g.bundle_package_name,
        anchor_project_id=g.anchor_project_id,
        devel_repository_id=g.devel_repository_id,
        stable_repository_id=g.stable_repository_id,
        target_distribution_id=g.target_distribution_id,
        members=members,
    )


@app.get("/api/release-groups", response_model=List[ReleaseGroupSchema])
async def get_release_groups(db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    return [_serialize_group(g) for g in db.query(models.ReleaseGroup).order_by(models.ReleaseGroup.id).all()]


@app.post("/api/release-groups", response_model=ReleaseGroupSchema)
async def create_release_group(body: ReleaseGroupCreate, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_admin)):
    if not _RPM_NAME_RE.match(body.bundle_package_name):
        raise HTTPException(status_code=422, detail="bundle_package_name contains invalid characters (only a-z, 0-9, . _ - allowed)")
    if db.query(models.ReleaseGroup).filter(models.ReleaseGroup.name == body.name).first():
        raise HTTPException(status_code=400, detail="Release group name already exists")
    g = models.ReleaseGroup(
        name=body.name,
        bundle_package_name=body.bundle_package_name,
        anchor_project_id=body.anchor_project_id,
        devel_repository_id=body.devel_repository_id,
        stable_repository_id=body.stable_repository_id,
        target_distribution_id=body.target_distribution_id,
    )
    db.add(g)
    db.commit()
    db.refresh(g)
    for pid in body.member_project_ids:
        db.add(models.ReleaseGroupMember(release_group_id=g.id, project_id=pid))
    db.commit()
    db.refresh(g)
    return _serialize_group(g)


@app.put("/api/release-groups/{group_id}", response_model=ReleaseGroupSchema)
async def update_release_group(group_id: int, body: ReleaseGroupUpdate, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_admin)):
    g = db.query(models.ReleaseGroup).filter(models.ReleaseGroup.id == group_id).first()
    if not g:
        raise HTTPException(status_code=404, detail="Release group not found")
    if body.name is not None:
        g.name = body.name
    if body.bundle_package_name is not None:
        if not _RPM_NAME_RE.match(body.bundle_package_name):
            raise HTTPException(status_code=422, detail="bundle_package_name contains invalid characters")
        g.bundle_package_name = body.bundle_package_name
    if body.anchor_project_id is not None:
        g.anchor_project_id = body.anchor_project_id
    if body.devel_repository_id is not None:
        g.devel_repository_id = body.devel_repository_id
    if body.stable_repository_id is not None:
        g.stable_repository_id = body.stable_repository_id
    if body.target_distribution_id is not None:
        g.target_distribution_id = body.target_distribution_id
    if body.member_project_ids is not None:
        db.query(models.ReleaseGroupMember).filter(
            models.ReleaseGroupMember.release_group_id == group_id
        ).delete()
        for pid in body.member_project_ids:
            db.add(models.ReleaseGroupMember(release_group_id=group_id, project_id=pid))
    db.commit()
    db.refresh(g)
    return _serialize_group(g)


@app.delete("/api/release-groups/{group_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_release_group(group_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_admin)):
    g = db.query(models.ReleaseGroup).filter(models.ReleaseGroup.id == group_id).first()
    if not g:
        raise HTTPException(status_code=404, detail="Release group not found")
    stable_count = db.query(models.Release).filter(
        models.Release.release_group_id == group_id,
        models.Release.channel == "stable",
    ).count()
    if stable_count > 0:
        raise HTTPException(status_code=400, detail=f"Cannot delete: {stable_count} release(s) are currently in stable channel")
    db.delete(g)
    db.commit()


@app.get("/api/release-groups/{group_id}/releases", response_model=List[ReleaseSchema])
async def get_releases(group_id: int, channel: Optional[str] = None, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    g = db.query(models.ReleaseGroup).filter(models.ReleaseGroup.id == group_id).first()
    if not g:
        raise HTTPException(status_code=404, detail="Release group not found")
    q = db.query(models.Release).filter(models.Release.release_group_id == group_id)
    if channel in ("devel", "stable"):
        q = q.filter(models.Release.channel == channel)
    releases = q.order_by(models.Release.id.desc()).all()
    return [_serialize_release(r) for r in releases]


@app.get("/api/releases/{release_id}", response_model=ReleaseSchema)
async def get_release(release_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    r = db.query(models.Release).filter(models.Release.id == release_id).first()
    if not r:
        raise HTTPException(status_code=404, detail="Release not found")
    return _serialize_release(r)


@app.post("/api/release-groups/{group_id}/releases", response_model=ReleaseSchema)
async def create_release(group_id: int, body: CreateReleaseRequest, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    from services.bundle_service import BundleService
    from services.deployment_service import DeploymentService

    g = db.query(models.ReleaseGroup).filter(models.ReleaseGroup.id == group_id).first()
    if not g:
        raise HTTPException(status_code=404, detail="Release group not found")

    member_ids = [m.project_id for m in g.members]
    if not member_ids:
        raise HTTPException(status_code=400, detail="Release group has no member projects")

    # Resolve builds: explicit build_id or latest successful build deployed to devel_repository
    locked = []
    for pid in member_ids:
        proj = db.query(models.Project).filter(models.Project.id == pid).first()
        if not proj:
            raise HTTPException(status_code=404, detail=f"Member project {pid} not found")

        explicit_bid = body.build_ids.get(str(pid))
        if explicit_bid is not None:
            build = db.query(models.Build).filter(
                models.Build.id == explicit_bid,
                models.Build.project_id == pid,
                models.Build.status == "success",
            ).first()
            if not build:
                raise HTTPException(status_code=400, detail=f"Build {explicit_bid} for project {pid} not found or not successful")
        else:
            # Latest successful build deployed to devel_repository
            depl = (
                db.query(models.Deployment)
                .join(models.Build, models.Deployment.build_id == models.Build.id)
                .filter(
                    models.Build.project_id == pid,
                    models.Build.status == "success",
                    models.Deployment.repository_id == g.devel_repository_id,
                    models.Deployment.status == "success",
                )
                .order_by(models.Deployment.id.desc())
                .first()
            )
            if not depl:
                raise HTTPException(
                    status_code=400,
                    detail=f"No successful deployment to devel repository found for project '{proj.name}' (id={pid})"
                )
            build = db.query(models.Build).filter(models.Build.id == depl.build_id).first()

        if not build.build_evr:
            raise HTTPException(status_code=400, detail=f"Build {build.id} for project '{proj.name}' has no EVR recorded")

        rpm_filenames = [os.path.basename(f) for f in (build.rpm_files or [])]
        locked.append({
            "project": proj,
            "build": build,
            "evr": build.build_evr,
            "filenames": rpm_filenames,
        })

    # Determine version/release_str from anchor project's locked build
    anchor_entry = next((e for e in locked if e["project"].id == g.anchor_project_id), None)
    if not anchor_entry:
        raise HTTPException(status_code=400, detail=f"Anchor project {g.anchor_project_id} is not a member of this release group")

    evr = anchor_entry["evr"]  # e.g. "1.0.0-83.el9"
    if "-" not in evr:
        raise HTTPException(status_code=400, detail=f"Anchor build EVR '{evr}' is not in version-release format")
    version, release_str = evr.split("-", 1)

    # Create the DB record first (with no bundle filename yet) so we get a real
    # release.id to embed in the bundle's Release field — prevents filename
    # collisions when the anchor version stays the same across releases.
    release = models.Release(
        release_group_id=group_id,
        version=version,
        release_str=release_str,
        channel="devel",
        bundle_rpm_filename=None,
        created_by_user_id=current_user.id,
    )
    db.add(release)
    db.flush()  # assigns release.id without committing

    # Embed release.id in the bundle's Release field: {anchor_base}.{id}%{?dist}
    # Format: "231.11.el9" (not "r11.231.el9") — rpmvercmp treats leading-letter
    # segments as older than numeric ones, so an r-prefix would make every new
    # release sort below any old purely-numeric release.
    _dist_m = re.search(r'(\.[a-z]+\d+)$', release_str)
    if _dist_m:
        bundle_release_str = f"{release_str[:_dist_m.start()]}.{release.id}%{{?dist}}"
    else:
        bundle_release_str = f"{release_str}.{release.id}"

    # Build the bundle RPM
    requires = [{"name": e["project"].build_config.rpm_name or e["project"].name, "evr": e["evr"]} for e in locked]
    svc = BundleService()
    success, build_log, rpm_filename = svc.build_bundle(
        release_id=release.id,
        bundle_name=g.bundle_package_name,
        version=version,
        release_str=bundle_release_str,
        requires=requires,
        container_image=g.target_distribution_id,
    )
    if not success:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Bundle build failed:\n{build_log}")

    release.bundle_rpm_filename = rpm_filename

    # Create release_builds records
    for e in locked:
        db.add(models.ReleaseBuild(
            release_id=release.id,
            project_id=e["project"].id,
            build_id=e["build"].id,
            rpm_evr=e["evr"],
            rpm_filenames=e["filenames"],
        ))

    # Deploy bundle RPM to devel repository
    bundle_local_path = svc.get_bundle_local_path(release.id, rpm_filename)
    devel_repo = g.devel_repository
    disto_path = db.query(models.RepositoryPath).filter(
        models.RepositoryPath.repository_id == g.devel_repository_id,
        models.RepositoryPath.distribution_id == g.target_distribution_id,
    ).first()
    if disto_path and os.path.exists(bundle_local_path):
        from services.ssh_service import SSHService
        ssh = SSHService()
        connected, msg = ssh.connect(devel_repo.host, devel_repo.username, devel_repo.password, devel_repo.ssh_key_path)
        if connected:
            sftp = ssh.client.open_sftp()
            try:
                remote_dir = disto_path.base_path
                ssh.client.exec_command(f"mkdir -p {remote_dir}")
                sftp.put(bundle_local_path, os.path.join(remote_dir, rpm_filename))
            finally:
                sftp.close()
            stdin, stdout, stderr = ssh.client.exec_command(f"createrepo --update {remote_dir}")
            stdout.read()
            ssh.close()

    db.add(models.ReleaseEvent(
        release_id=release.id,
        action="created",
        user_id=current_user.id,
        detail={"version": version, "release_str": release_str, "bundle_rpm": rpm_filename},
    ))
    db.commit()
    db.refresh(release)
    return _serialize_release(release)


@app.post("/api/releases/{release_id}/promote", response_model=ReleaseSchema)
async def promote_release(release_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_admin)):
    from services.bundle_service import BundleService, RELEASES_ROOT
    from services.ssh_service import SSHService

    r = db.query(models.Release).filter(models.Release.id == release_id).first()
    if not r:
        raise HTTPException(status_code=404, detail="Release not found")
    if r.channel != "devel":
        raise HTTPException(status_code=400, detail="Release is not in devel channel")

    g = r.release_group
    devel_repo = g.devel_repository
    stable_repo = g.stable_repository

    if devel_repo.host != stable_repo.host:
        raise HTTPException(
            status_code=400,
            detail=f"Promotion requires devel and stable repositories on the same SSH host (devel={devel_repo.host}, stable={stable_repo.host})"
        )

    devel_path_rec = db.query(models.RepositoryPath).filter(
        models.RepositoryPath.repository_id == g.devel_repository_id,
        models.RepositoryPath.distribution_id == g.target_distribution_id,
    ).first()
    stable_path_rec = db.query(models.RepositoryPath).filter(
        models.RepositoryPath.repository_id == g.stable_repository_id,
        models.RepositoryPath.distribution_id == g.target_distribution_id,
    ).first()

    if not devel_path_rec:
        raise HTTPException(status_code=400, detail=f"No devel repository path configured for distribution '{g.target_distribution_id}'")
    if not stable_path_rec:
        raise HTTPException(status_code=400, detail=f"No stable repository path configured for distribution '{g.target_distribution_id}'")

    devel_path = devel_path_rec.base_path
    stable_path = stable_path_rec.base_path

    # Collect all filenames: component RPMs + bundle RPM
    all_filenames = []
    for rb in r.locked_builds:
        all_filenames.extend(rb.rpm_filenames or [])
    if r.bundle_rpm_filename:
        all_filenames.append(r.bundle_rpm_filename)

    ssh = SSHService()
    connected, msg = ssh.connect(stable_repo.host, stable_repo.username, stable_repo.password, stable_repo.ssh_key_path)
    if not connected:
        raise HTTPException(status_code=500, detail=f"SSH connection to stable repo failed: {msg}")

    try:
        stdin, stdout, stderr = ssh.client.exec_command(f"mkdir -p {stable_path}")
        if stdout.channel.recv_exit_status() != 0:
            raise HTTPException(status_code=500, detail=f"Failed to create stable directory: {stderr.read().decode()}")

        for filename in all_filenames:
            src = f"{devel_path}/{filename}"
            dst = f"{stable_path}/{filename}"
            cmd = f"cp {src} {dst}"
            stdin, stdout, stderr = ssh.client.exec_command(cmd)
            rc = stdout.channel.recv_exit_status()
            if rc != 0:
                err = stderr.read().decode().strip()
                raise HTTPException(status_code=500, detail=f"Failed to copy {filename}: {err}")

        stdin, stdout, stderr = ssh.client.exec_command(f"createrepo --update {stable_path}")
        rc = stdout.channel.recv_exit_status()
        if rc != 0:
            err = stderr.read().decode().strip()
            raise HTTPException(status_code=500, detail=f"createrepo failed on stable: {err}")
    finally:
        ssh.close()

    from datetime import datetime as _dt
    r.channel = "stable"
    r.promoted_at = _dt.now(tz=__import__('datetime').timezone.utc)
    r.promoted_by_user_id = current_user.id
    db.add(models.ReleaseEvent(
        release_id=r.id,
        action="promoted",
        user_id=current_user.id,
        detail={"files_copied": len(all_filenames)},
    ))
    db.commit()
    db.refresh(r)
    return _serialize_release(r)


@app.post("/api/releases/{release_id}/revert", response_model=ReleaseSchema)
async def revert_release(release_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_admin)):
    from services.ssh_service import SSHService

    r = db.query(models.Release).filter(models.Release.id == release_id).first()
    if not r:
        raise HTTPException(status_code=404, detail="Release not found")
    if r.channel != "stable":
        raise HTTPException(status_code=400, detail="Release is not in stable channel")

    g = r.release_group
    stable_repo = g.stable_repository
    stable_path_rec = db.query(models.RepositoryPath).filter(
        models.RepositoryPath.repository_id == g.stable_repository_id,
        models.RepositoryPath.distribution_id == g.target_distribution_id,
    ).first()
    if not stable_path_rec:
        raise HTTPException(status_code=400, detail=f"No stable repository path configured for distribution '{g.target_distribution_id}'")

    stable_path = stable_path_rec.base_path

    # Find all filenames for this release
    my_filenames = set()
    for rb in r.locked_builds:
        my_filenames.update(rb.rpm_filenames or [])
    if r.bundle_rpm_filename:
        my_filenames.add(r.bundle_rpm_filename)

    # Do NOT remove files that are also locked by another stable release
    other_stable_releases = db.query(models.Release).filter(
        models.Release.release_group_id == g.id,
        models.Release.channel == "stable",
        models.Release.id != release_id,
    ).all()
    protected = set()
    for other in other_stable_releases:
        for rb in other.locked_builds:
            protected.update(rb.rpm_filenames or [])
        if other.bundle_rpm_filename:
            protected.add(other.bundle_rpm_filename)

    to_remove = my_filenames - protected

    ssh = SSHService()
    connected, msg = ssh.connect(stable_repo.host, stable_repo.username, stable_repo.password, stable_repo.ssh_key_path)
    if not connected:
        raise HTTPException(status_code=500, detail=f"SSH connection to stable repo failed: {msg}")

    try:
        for filename in to_remove:
            cmd = f"rm -f {stable_path}/{filename}"
            ssh.client.exec_command(cmd)

        stdin, stdout, stderr = ssh.client.exec_command(f"createrepo --update {stable_path}")
        rc = stdout.channel.recv_exit_status()
        if rc != 0:
            err = stderr.read().decode().strip()
            raise HTTPException(status_code=500, detail=f"createrepo failed: {err}")
    finally:
        ssh.close()

    r.channel = "devel"
    r.promoted_at = None
    r.promoted_by_user_id = None
    db.add(models.ReleaseEvent(
        release_id=r.id,
        action="reverted",
        user_id=current_user.id,
        detail={"files_removed_from_stable": list(to_remove)},
    ))
    db.commit()
    db.refresh(r)
    return _serialize_release(r)


@app.delete("/api/releases/{release_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_release(release_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_admin)):
    from services.bundle_service import BundleService
    r = db.query(models.Release).filter(models.Release.id == release_id).first()
    if not r:
        raise HTTPException(status_code=404, detail="Release not found")
    if r.channel == "stable":
        raise HTTPException(status_code=400, detail="Cannot delete a release that is in stable channel. Revert it first.")
    BundleService().cleanup(r.id)
    db.delete(r)
    db.commit()


def auto_deploy_build(build, project_id, db):
    """Auto-deploy a successful build to targets with auto_publish=True, using per-distro paths."""
    targets = db.query(models.DeploymentTarget).filter(
        models.DeploymentTarget.project_id == project_id,
        models.DeploymentTarget.auto_publish == True
    ).all()

    if not targets:
        return

    print(f"Auto-publishing build {build.id} (distro={build.target_distro}) to {len(targets)} targets...")
    deploy_service = DeploymentService(db)

    for target in targets:
        # GitHub Releases repos don't use per-distro paths — deploy directly
        repo = db.query(models.Repository).filter(models.Repository.id == target.repository_id).first()
        if repo and getattr(repo, 'repo_type', 'ssh') == 'github_releases':
            override_base_path = None
        else:
            # SSH repos: find matching RepositoryPath for this build's distro
            override_base_path = None
            if build.target_distro:
                repo_path = db.query(models.RepositoryPath).filter(
                    models.RepositoryPath.repository_id == target.repository_id,
                    models.RepositoryPath.distribution_id == build.target_distro
                ).first()

                if not repo_path:
                    # No path configured for this distro - skip with log
                    deployment = models.Deployment(
                        build_id=build.id,
                        repository_id=target.repository_id,
                        status="skipped",
                        deployed_at=time.strftime("%Y-%m-%d %H:%M:%S"),
                        log=f"No repository path configured for distribution '{build.target_distro}'. Skipping."
                    )
                    db.add(deployment)
                    db.commit()
                    print(f"Auto-publish skipped for target {target.id}: no path for {build.target_distro}")
                    continue

                override_base_path = repo_path.base_path

        deployment = models.Deployment(
            build_id=build.id,
            repository_id=target.repository_id,
            status="running",
            deployed_at=time.strftime("%Y-%m-%d %H:%M:%S")
        )
        db.add(deployment)
        db.commit()
        db.refresh(deployment)

        success, log = deploy_service.deploy_build(
            build.id,
            target.repository_id,
            bool(target.run_createrepo),
            target.custom_path,
            override_base_path=override_base_path
        )

        deployment.status = "success" if success else "failed"
        deployment.log = log
        db.commit()
        print(f"Auto-publish to target {target.id}: {deployment.status}")


def _run_sequential_builds(build_ids: list, project_id: int, build_number: int, previous_status: str):
    """Run builds one at a time. Handles 'skipped' (exit 42) and propagates it to remaining builds."""
    skip_remaining = False
    any_failed = False
    for bid in build_ids:
        cancel_evt = threading.Event()
        _cancel_events[bid] = cancel_evt
        db_inner = SessionLocal()
        try:
            build = db_inner.query(models.Build).filter(models.Build.id == bid).first()
            if not build:
                continue

            if skip_remaining:
                build.status = "skipped"
                db_inner.commit()
                continue

            build.status = "running"
            db_inner.commit()

            project_obj = db_inner.query(models.Project).filter(models.Project.id == project_id).first()
            max_minutes = project_obj.max_build_minutes if project_obj and project_obj.max_build_minutes else 15

            builder = RPMWorks()
            builder.start_build(bid, project_id, SessionLocal, cancel_event=cancel_evt, max_build_minutes=max_minutes)

            db_inner.refresh(build)

            if build.status == "skipped":
                skip_remaining = True
            elif build.status == "success":
                auto_deploy_build(build, project_id, db_inner)
            elif build.status == "cancelled":
                skip_remaining = True
                any_failed = True
            else:
                any_failed = True
        except Exception as e:
            print(f"Build {bid} error: {e}")
            any_failed = True
        finally:
            _cancel_events.pop(bid, None)
            db_inner.close()

    db_final = SessionLocal()
    try:
        proj = db_final.query(models.Project).filter(models.Project.id == project_id).first()
        if proj:
            all_builds = db_final.query(models.Build).filter(
                models.Build.build_number == build_number,
                models.Build.project_id == project_id
            ).all()
            statuses = [b.status for b in all_builds]
            if all(s == "skipped" for s in statuses):
                proj.status = previous_status  # restore pre-build status — nothing happened
            elif all(s in ("success", "skipped") for s in statuses):
                proj.status = "success"
            elif any(s in ("failed", "cancelled") for s in statuses):
                proj.status = "failed"
            else:
                proj.status = "success"
            db_final.commit()
    except Exception as e:
        print(f"Final status update error: {e}")
    finally:
        db_final.close()


def _trigger_cron_build(project_id: int):
    """Called by the cron scheduler: create build records and launch sequential runner in a thread."""
    import threading
    db = SessionLocal()
    try:
        project = db.query(models.Project).filter(models.Project.id == project_id).first()
        if not project or project.status == "running":
            return
        result = _start_build_core(project, "Scheduled build", db, triggered_by="scheduled")
        if result is None:
            return
        build_ids, build_number, previous_status = result
    finally:
        db.close()
    t = threading.Thread(
        target=_run_sequential_builds,
        args=(build_ids, project_id, build_number, previous_status),
        daemon=True
    )
    t.start()


async def _cron_scheduler_loop():
    """Wakes up every minute and triggers builds for projects with a due cron schedule."""
    if not _CRONITER_AVAILABLE:
        print("WARNING: croniter not installed — scheduled builds disabled")
        return
    while True:
        await asyncio.sleep(60)
        now_utc = datetime.now(timezone.utc)
        # Cron expressions are evaluated in server local time so that
        # e.g. "33 21 * * *" means 21:33 local, not 21:33 UTC.
        now_local = datetime.now()
        db = SessionLocal()
        try:
            projects = db.query(models.Project).filter(
                models.Project.cron_schedule.isnot(None)
            ).all()
            for project in projects:
                try:
                    cron = CronIter(project.cron_schedule, now_local)
                    prev_due = cron.get_prev(datetime)  # naive local datetime
                    last_run = project.cron_last_run
                    # Convert tz-aware last_run to naive local for comparison
                    last_run_local = last_run.astimezone().replace(tzinfo=None) if last_run else None
                    if last_run_local is None or prev_due > last_run_local:
                        print(f"Cron: triggering scheduled build for '{project.name}'")
                        project.cron_last_run = now_utc
                        db.commit()
                        _trigger_cron_build(project.id)
                except Exception as e:
                    print(f"Cron scheduler error for project '{project.name}': {e}")
        except Exception as e:
            print(f"Cron scheduler loop error: {e}")
        finally:
            db.close()


def _start_build_core(project: models.Project, changelog_message: Optional[str], db: Session, triggered_by: Optional[str] = None, trigger_group_id: Optional[int] = None):
    """Create Build records and update project status. Returns (build_ids, build_number, previous_status) or None on error."""
    target_distros = [d.id for d in project.distributions]
    if not target_distros:
        return None

    build_config = project.build_config
    if build_config and build_config.auto_increment_release:
        try:
            import re as _re
            current_release = build_config.release or "0"
            matches = list(_re.finditer(r'\d+', current_release))
            if matches:
                last_match = matches[-1]
                num = int(last_match.group()) + 1
                new_release = current_release[:last_match.start()] + str(num) + current_release[last_match.end():]
                build_config.release = new_release
                db.commit()
                db.refresh(project)
        except Exception as e:
            print(f"Failed to auto-increment release: {e}")

    max_builds = project.max_builds if project.max_builds is not None else 10
    from sqlalchemy import func as sa_func, distinct
    distinct_build_numbers = db.query(sa_func.count(distinct(models.Build.build_number))).filter(
        models.Build.project_id == project.id
    ).scalar() or 0

    if distinct_build_numbers >= max_builds:
        to_delete_count = distinct_build_numbers - max_builds + 1
        oldest_numbers = db.query(models.Build.build_number).filter(
            models.Build.project_id == project.id
        ).group_by(models.Build.build_number).order_by(models.Build.build_number.asc()).limit(to_delete_count).all()
        oldest_numbers = [r[0] for r in oldest_numbers]
        if oldest_numbers:
            builds_to_delete = db.query(models.Build).filter(
                models.Build.project_id == project.id,
                models.Build.build_number.in_(oldest_numbers)
            ).all()
            for b in builds_to_delete:
                locked = db.query(models.ReleaseBuild).filter(
                    models.ReleaseBuild.build_id == b.id
                ).first()
                if locked:
                    print(f"Retention: skipping deletion of build {b.id} (locked by a release)")
                    continue
                delete_build_files(b.id)
                db.delete(b)
            db.commit()

    build_number = int(time.time())
    started_at = time.strftime("%Y-%m-%d %H:%M:%S")
    build_ids = []

    for distro_id in target_distros:
        new_build = models.Build(
            project_id=project.id,
            build_number=build_number,
            version=project.build_config.version,
            target_distro=distro_id,
            status="pending",
            started_at=started_at,
            changelog_message=changelog_message or None,
            triggered_by=triggered_by,
            trigger_group_id=trigger_group_id,
        )
        db.add(new_build)
        db.commit()
        db.refresh(new_build)
        build_ids.append(new_build.id)

    previous_status = project.status
    project.status = "running"
    project.last_build = started_at
    db.commit()
    db.refresh(project)
    return build_ids, build_number, previous_status


def _start_build_for_project(project: models.Project, changelog_message: Optional[str], background_tasks: BackgroundTasks, db: Session, triggered_by: Optional[str] = None, trigger_group_id: Optional[int] = None):
    """Core build-starting logic, shared between single-project and build-group endpoints."""
    result = _start_build_core(project, changelog_message, db, triggered_by=triggered_by, trigger_group_id=trigger_group_id)
    if result is None:
        raise HTTPException(status_code=400, detail="No target distributions configured for this project")
    build_ids, build_number, previous_status = result
    background_tasks.add_task(_run_sequential_builds, build_ids, project.id, build_number, previous_status)
    return {"message": "Build started", "project_id": project.id, "build_ids": build_ids, "build_number": build_number}


@app.post("/api/build/start")
async def start_build(req: BuildRequest, background_tasks: BackgroundTasks, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    project = db.query(models.Project).filter(models.Project.id == req.project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    if not check_project_access(project, current_user):
        raise HTTPException(status_code=403, detail="Access denied")

    return _start_build_for_project(project, req.changelog_message, background_tasks, db, triggered_by=current_user.username)


@app.post("/api/project-groups/{group_id}/build")
async def build_project_group(group_id: int, background_tasks: BackgroundTasks, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    group = db.query(models.ProjectGroup).filter(models.ProjectGroup.id == group_id).first()
    if not group:
        raise HTTPException(status_code=404, detail="Project group not found")

    projects = (
        db.query(models.Project)
        .join(models.ProjectGroupMembership,
              (models.ProjectGroupMembership.project_id == models.Project.id) &
              (models.ProjectGroupMembership.group_id == group_id))
        .order_by(models.ProjectGroupMembership.group_order.asc(), models.Project.id.asc())
        .all()
    )

    results = []
    skipped = []
    for project in projects:
        if not check_project_access(project, current_user):
            skipped.append({"project_id": project.id, "name": project.name, "reason": "access denied"})
            continue
        if not project.distributions:
            skipped.append({"project_id": project.id, "name": project.name, "reason": "no distributions configured"})
            continue
        results.append(_start_build_for_project(project, None, background_tasks, db, triggered_by=current_user.username, trigger_group_id=group_id))

    if not results:
        detail = "No buildable projects found in this group"
        if skipped:
            detail += ": " + "; ".join(f"{s['name']} ({s['reason']})" for s in skipped)
        raise HTTPException(status_code=400, detail=detail)

    return {"message": "Builds started", "builds": results, "skipped": skipped}


class ProjectGroupsUpdate(BaseModel):
    group_ids: List[int]

@app.put("/api/projects/{project_id}/groups", response_model=Project)
async def update_project_groups(project_id: int, body: ProjectGroupsUpdate, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    project = db.query(models.Project).filter(models.Project.id == project_id).first()
    if not project or not check_project_access(project, current_user):
        raise HTTPException(status_code=404, detail="Project not found")

    # Validate all group ids exist
    requested = set(body.group_ids)
    if requested:
        found = {g.id for g in db.query(models.ProjectGroup).filter(models.ProjectGroup.id.in_(requested)).all()}
        missing = requested - found
        if missing:
            raise HTTPException(status_code=404, detail=f"Group(s) not found: {missing}")

    # Replace memberships
    db.query(models.ProjectGroupMembership).filter(
        models.ProjectGroupMembership.project_id == project_id
    ).delete()
    for idx, gid in enumerate(body.group_ids):
        db.add(models.ProjectGroupMembership(project_id=project_id, group_id=gid, group_order=idx))

    # Keep project_group_id in sync with first group (backwards compat)
    project.project_group_id = body.group_ids[0] if body.group_ids else None
    db.commit()
    db.refresh(project)

    proj = Project.model_validate(project)
    proj.group_ids = body.group_ids
    return proj


@app.get("/api/builds/{build_id}/download/{filename}")
async def download_build_artifact(build_id: int, filename: str, db: Session = Depends(get_db)):
    build = db.query(models.Build).filter(models.Build.id == build_id).first()
    if not build:
        raise HTTPException(status_code=404, detail="Build not found")
    
    # Find the file in the rpm_files list
    file_path = None
    if build.rpm_files:
        for path in build.rpm_files:
            if os.path.basename(path) == filename:
                file_path = path
                break
    
    if not file_path or not os.path.exists(file_path):
        raise HTTPException(status_code=404, detail="File not found")
        
    return FileResponse(file_path, filename=filename)

@app.post("/api/token", response_model=Token)
async def login_for_access_token(form_data: OAuth2PasswordRequestForm = Depends(), db: Session = Depends(get_db)):
    _unauth = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Incorrect username or password",
        headers={"WWW-Authenticate": "Bearer"},
    )
    # Always try local auth first (local users never fall through to LDAP)
    local_user = db.query(models.User).filter(
        models.User.username == form_data.username,
        models.User.auth_source == "local",
    ).first()

    if local_user:
        if not auth_utils.verify_password(form_data.password, local_user.hashed_password):
            raise _unauth
        if not local_user.is_active:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Account is disabled", headers={"WWW-Authenticate": "Bearer"})
        user = local_user
    else:
        # No local user — try LDAP if enabled
        ldap_cfg = db.query(models.LdapSettings).filter(models.LdapSettings.id == 1).first()
        if not ldap_cfg or not ldap_cfg.enabled:
            print(f"[LDAP] login attempt for '{form_data.username}' rejected — LDAP is not enabled", flush=True)
            raise _unauth

        result = _ldap_authenticate(form_data.username, form_data.password, ldap_cfg)
        if result is None:
            raise _unauth

        # Auto-provision or refresh LDAP user
        user = db.query(models.User).filter(
            models.User.username == form_data.username,
            models.User.auth_source == "ldap",
        ).first()
        if not user:
            role = "admin" if result.get("is_admin") else "user"
            user = models.User(
                username=form_data.username,
                hashed_password="!ldap",
                role=role,
                auth_source="ldap",
                is_active=True,
            )
            db.add(user)
            db.commit()
            db.refresh(user)
        else:
            if not user.is_active:
                raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Account is disabled", headers={"WWW-Authenticate": "Bearer"})

    access_token_expires = auth_utils.timedelta(minutes=auth_utils.ACCESS_TOKEN_EXPIRE_MINUTES)
    access_token = auth_utils.create_access_token(
        data={"sub": user.username}, expires_delta=access_token_expires
    )
    return {"access_token": access_token, "token_type": "bearer"}

@app.post("/api/users", response_model=User)
async def create_user(user: UserCreate, db: Session = Depends(get_db)):
    # Check if user exists
    db_user = db.query(models.User).filter(models.User.username == user.username).first()
    if db_user:
        raise HTTPException(status_code=400, detail="Username already registered")

    # Check if this is the first user (will become admin)
    user_count = db.query(models.User).count()
    is_first_user = user_count == 0

    # If not first user, check if registration is allowed
    if not is_first_user:
        allow_reg = get_system_setting(db, "allow_registration", "true")
        if allow_reg.lower() != "true":
            raise HTTPException(status_code=403, detail="Registration is disabled")

    hashed_password = auth_utils.get_password_hash(user.password)
    role = "admin" if is_first_user else "user"
    db_user = models.User(username=user.username, hashed_password=hashed_password, role=role)
    db.add(db_user)
    db.commit()
    db.refresh(db_user)
    return db_user

@app.get("/api/users/me", response_model=User)
async def read_users_me(current_user: models.User = Depends(get_current_user)):
    return current_user

def _log_tail(log: Optional[str], n: int = 3) -> Optional[str]:
    if not log:
        return None
    lines = [l for l in log.splitlines() if l.strip()]
    return "\n".join(lines[-n:]) if lines else None

@app.get("/api/projects", response_model=List[Project])
async def get_projects(db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    projects = db.query(models.Project).order_by(models.Project.group_order.asc(), models.Project.id.asc()).all()

    all_project_ids = [p.id for p in projects]

    # Latest build (any status) per project — for last_build timestamp and last_build_id
    latest_build_map: dict = {}
    if all_project_ids:
        subq_latest = (
            db.query(models.Build.project_id, func.max(models.Build.id).label('max_id'))
            .filter(models.Build.project_id.in_(all_project_ids))
            .group_by(models.Build.project_id)
            .subquery()
        )
        for b in db.query(models.Build).join(subq_latest, models.Build.id == subq_latest.c.max_id).all():
            latest_build_map[b.project_id] = b

    # Latest FAILED build per project — for log_tail on failed projects
    failed_ids = [p.id for p in projects if p.status == 'failed']
    failed_build_map: dict = {}
    if failed_ids:
        subq_failed = (
            db.query(models.Build.project_id, func.max(models.Build.id).label('max_id'))
            .filter(models.Build.project_id.in_(failed_ids), models.Build.status == 'failed')
            .group_by(models.Build.project_id)
            .subquery()
        )
        for b in db.query(models.Build).join(subq_failed, models.Build.id == subq_failed.c.max_id).all():
            failed_build_map[b.project_id] = b

    # Fetch all group memberships in one query
    all_memberships = db.query(models.ProjectGroupMembership).all()
    memberships_by_project: dict = {}
    for m in all_memberships:
        memberships_by_project.setdefault(m.project_id, []).append(m.group_id)

    result = []
    for p in projects:
        proj = Project.model_validate(p)
        if p.id in latest_build_map:
            lb = latest_build_map[p.id]
            proj.last_build_id = lb.id
            if lb.started_at:
                proj.last_build = lb.started_at
        if p.id in failed_build_map:
            proj.log_tail = _log_tail(failed_build_map[p.id].build_log)
        proj.group_ids = memberships_by_project.get(p.id, [])
        result.append(proj)
    return result

@app.post("/api/projects", response_model=Project)
async def create_project(project_in: ProjectCreate, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    # 1. Create Project entry with owner
    db_project = models.Project(
        name=project_in.name,
        description=project_in.description,
        status="pending",
        user_id=current_user.id
    )
    db.add(db_project)
    db.commit()
    db.refresh(db_project)

    # 2. Create SourceConfig entry
    db_source = models.SourceConfig(
        project_id=db_project.id,
        host=project_in.host,
        username=project_in.username,
        password=project_in.password,
        path=project_in.path,
        ssh_key_path=project_in.ssh_key
    )
    db.add(db_source)
    db.commit()
    
    return db_project

# Helper to delete build files
def delete_build_files(build_id: int):
    # Use env var for consistency
    workspace_dir = os.getenv("WORKSPACE_DIR", "build-workspace")
    build_path = os.path.abspath(os.path.join(workspace_dir, str(build_id)))
    if os.path.exists(build_path):
        shutil.rmtree(build_path)

@app.delete("/api/projects/{project_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_project(project_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_admin)):
    project = db.query(models.Project).filter(models.Project.id == project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    # Delete build directories
    if project.builds:
        for build in project.builds:
            delete_build_files(build.id)
            
    db.delete(project)
    db.commit()
    return None

@app.delete("/api/builds/{build_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_build(build_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    build = db.query(models.Build).filter(models.Build.id == build_id).first()
    if not build:
        raise HTTPException(status_code=404, detail="Build not found")

    if not check_project_access(build.project, current_user):
        raise HTTPException(status_code=403, detail="Access denied")

    project = build.project
    delete_build_files(build_id)
    db.delete(build)
    db.flush()

    # If the project was stuck as "running", recalculate its status from remaining builds
    if project and project.status == "running":
        remaining = db.query(models.Build).filter(
            models.Build.project_id == project.id,
            models.Build.status == "running"
        ).first()
        if not remaining:
            latest = db.query(models.Build).filter(
                models.Build.project_id == project.id
            ).order_by(models.Build.id.desc()).first()
            project.status = latest.status if latest else "idle"

    db.commit()
    return None

@app.post("/api/builds/{build_id}/cancel", status_code=status.HTTP_204_NO_CONTENT)
async def cancel_build(build_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    build = db.query(models.Build).filter(models.Build.id == build_id).first()
    if not build:
        raise HTTPException(status_code=404, detail="Build not found")
    if not check_project_access(build.project, current_user):
        raise HTTPException(status_code=403, detail="Access denied")
    if build.status != "running":
        raise HTTPException(status_code=400, detail="Build is not running")

    cancel_evt = _cancel_events.get(build_id)
    if cancel_evt:
        cancel_evt.set()
    else:
        # No active thread (e.g. server was restarted) — mark directly
        build.status = "cancelled"
        if build.build_log:
            build.build_log += "\n[Cancelled by user]"
        else:
            build.build_log = "[Cancelled by user]"
        if build.project:
            build.project.status = "failed"
        db.commit()
    return None

@app.put("/api/projects/{project_id}", response_model=Project)
async def update_project(project_id: int, project_update: ProjectUpdate, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    project = db.query(models.Project).filter(models.Project.id == project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    if not check_project_access(project, current_user):
        raise HTTPException(status_code=403, detail="Access denied")

    if project_update.name is not None:
        # Check uniqueness if name changed
        if project_update.name != project.name:
            existing = db.query(models.Project).filter(models.Project.name == project_update.name).first()
            if existing:
                raise HTTPException(status_code=400, detail="Project name already exists")
        project.name = project_update.name
        
    if project_update.description is not None:
        project.description = project_update.description
        
    if project_update.max_builds is not None:
        project.max_builds = project_update.max_builds

    if project_update.max_build_minutes is not None:
        project.max_build_minutes = max(1, project_update.max_build_minutes)

    if project_update.notes is not None:
        project.notes = project_update.notes

    if "project_group_id" in project_update.model_fields_set:
        new_gid = project_update.project_group_id
        if new_gid is not None:
            group = db.query(models.ProjectGroup).filter(models.ProjectGroup.id == new_gid).first()
            if not group:
                raise HTTPException(status_code=404, detail="Project group not found")
        project.project_group_id = new_gid
        # Sync junction table: replace all memberships with just this one group (or none)
        db.query(models.ProjectGroupMembership).filter(
            models.ProjectGroupMembership.project_id == project.id
        ).delete()
        if new_gid is not None:
            db.add(models.ProjectGroupMembership(project_id=project.id, group_id=new_gid, group_order=0))

    if "cron_schedule" in project_update.model_fields_set:
        new_schedule = project_update.cron_schedule or None
        if new_schedule is not None:
            if not _CRONITER_AVAILABLE:
                raise HTTPException(status_code=500, detail="croniter not installed — cannot validate cron expression")
            if not CronIter.is_valid(new_schedule):
                raise HTTPException(status_code=400, detail=f"Invalid cron expression: '{new_schedule}'. Expected 5 fields (minute hour day month weekday), e.g. '15 21 * * *'")
        project.cron_schedule = new_schedule

    db.commit()
    db.refresh(project)
    return project

class ProjectCloneRequest(BaseModel):
    name: str

@app.post("/api/projects/{project_id}/clone", response_model=Project)
async def clone_project(project_id: int, req: ProjectCloneRequest, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    """Clone a project with all its configuration to a new project"""
    # Get source project
    source_project = db.query(models.Project).filter(models.Project.id == project_id).first()
    if not source_project:
        raise HTTPException(status_code=404, detail="Project not found")

    if not check_project_access(source_project, current_user):
        raise HTTPException(status_code=403, detail="Access denied")

    # Check if name already exists
    existing = db.query(models.Project).filter(models.Project.name == req.name).first()
    if existing:
        raise HTTPException(status_code=400, detail="Project name already exists")

    # Create new project (owned by current user)
    new_project = models.Project(
        name=req.name,
        description=source_project.description,
        status="pending",
        max_builds=source_project.max_builds,
        max_build_minutes=source_project.max_build_minutes,
        notes=source_project.notes,
        user_id=current_user.id
    )
    db.add(new_project)
    db.commit()
    db.refresh(new_project)

    # Clone source_config
    if source_project.source_config:
        src = source_project.source_config
        new_source = models.SourceConfig(
            project_id=new_project.id,
            host=src.host,
            username=src.username,
            password=src.password,
            ssh_key_path=src.ssh_key_path,
            path=src.path,
            include_patterns=src.include_patterns.copy() if src.include_patterns else [],
            exclude_patterns=src.exclude_patterns.copy() if src.exclude_patterns else [],
            pre_fetch_script=src.pre_fetch_script,
            post_build_script=src.post_build_script,
            remote_command=src.remote_command
        )
        db.add(new_source)

    # Clone build_config
    if source_project.build_config:
        bc = source_project.build_config
        new_build_config = models.BuildConfig(
            project_id=new_project.id,
            spec_template=bc.spec_template,
            version=bc.version,
            release=bc.release,
            build_arch=bc.build_arch,
            target_distro=bc.target_distro,
            build_requires=bc.build_requires.copy() if bc.build_requires else None,
            rpmbuild_opts=bc.rpmbuild_opts.copy() if bc.rpmbuild_opts else None,
            auto_increment_release=bc.auto_increment_release,
            file_mappings=bc.file_mappings.copy() if bc.file_mappings else [],
            rpm_name=bc.rpm_name,
            use_extra_name_vars=bc.use_extra_name_vars,
            timestamp_format=bc.timestamp_format,
            extra_vars_target=bc.extra_vars_target,
            use_raw_spec=bc.use_raw_spec,
            inject_changelog=bc.inject_changelog
        )
        db.add(new_build_config)

    # Clone project_distributions
    for distro in source_project.distributions:
        db.execute(models.project_distributions.insert().values(
            project_id=new_project.id,
            distribution_id=distro.id
        ))

    # Clone deployment_targets
    if source_project.deployment_targets:
        for target in source_project.deployment_targets:
            new_target = models.DeploymentTarget(
                project_id=new_project.id,
                repository_id=target.repository_id,
                auto_publish=target.auto_publish,
                run_createrepo=target.run_createrepo,
                custom_path=target.custom_path
            )
            db.add(new_target)

    db.commit()
    db.refresh(new_project)
    return new_project

class SpecUpdateRequest(BaseModel):
    spec_template: str

@app.put("/api/projects/{project_id}/spec")
async def update_project_spec(
    project_id: int,
    req: SpecUpdateRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user)
):
    project = db.query(models.Project).filter(models.Project.id == project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    if not check_project_access(project, current_user):
        raise HTTPException(status_code=403, detail="Access denied")

    db_build_config = db.query(models.BuildConfig).filter(models.BuildConfig.project_id == project_id).first()
    if not db_build_config:
        db_build_config = models.BuildConfig(project_id=project_id)
        db.add(db_build_config)

    db_build_config.spec_template = req.spec_template
    db.commit()
    return {"ok": True}

class SpecValidationRequest(BaseModel):
    content: str

@app.post("/api/build/validate")
async def validate_spec(req: SpecValidationRequest):
    if not req.content:
        raise HTTPException(status_code=400, detail="Spec content empty")
    
    spec_content = req.content
    # Simple syntax check
    errors = []
    if "Name:" not in spec_content:
        errors.append("Missing 'Name:' directive")
    if "Version:" not in spec_content:
        errors.append("Missing 'Version:' directive")
    if "Release:" not in spec_content:
        errors.append("Missing 'Release:' directive")
    if "%description" not in spec_content:
        errors.append("Missing '%description' section")
        
    if errors:
        return {"valid": False, "errors": errors}
        
    return {"valid": True, "errors": []}

@app.get("/api/projects/{project_id}", response_model=ProjectDetail)
async def get_project(project_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    project = db.query(models.Project).filter(models.Project.id == project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    if not check_project_access(project, current_user):
        raise HTTPException(status_code=403, detail="Access denied")

    # Build response manually to inject target_distros from project.distributions
    bc = project.build_config
    build_config_data = None
    if bc:
        build_config_data = BuildConfig(
            spec_template=bc.spec_template,
            version=bc.version,
            release=bc.release,
            build_arch=bc.build_arch,
            target_distros=[d.id for d in project.distributions],
            build_requires=bc.build_requires,
            auto_increment_release=bc.auto_increment_release,
            file_mappings=bc.file_mappings or [],
            rpm_name=bc.rpm_name,
            use_extra_name_vars=bc.use_extra_name_vars,
            timestamp_format=bc.timestamp_format or "%y%m%d%H%M",
            extra_vars_target=bc.extra_vars_target or "name",
            use_raw_spec=bc.use_raw_spec,
            inject_changelog=bc.inject_changelog or False,
        )

    memberships = db.query(models.ProjectGroupMembership).filter(
        models.ProjectGroupMembership.project_id == project_id
    ).order_by(models.ProjectGroupMembership.group_order).all()
    group_ids = [m.group_id for m in memberships]

    latest_build = (
        db.query(models.Build)
        .filter(models.Build.project_id == project_id)
        .order_by(models.Build.id.desc())
        .first()
    )
    latest_failed_build = (
        db.query(models.Build)
        .filter(models.Build.project_id == project_id, models.Build.status == 'failed')
        .order_by(models.Build.id.desc())
        .first()
    )

    last_build_ts = (latest_build.started_at if latest_build and latest_build.started_at else project.last_build)

    return ProjectDetail(
        id=project.id,
        name=project.name,
        description=project.description,
        status=project.status,
        last_build=last_build_ts,
        created_at=project.created_at,
        max_builds=project.max_builds,
        max_build_minutes=project.max_build_minutes if project.max_build_minutes is not None else 15,
        notes=project.notes,
        user_id=project.user_id,
        project_group_id=project.project_group_id,
        group_order=project.group_order,
        group_ids=group_ids,
        cron_schedule=project.cron_schedule,
        source_config=project.source_config,
        build_config=build_config_data,
        builds=project.builds,
        last_build_id=latest_build.id if latest_build else None,
        log_tail=_log_tail(latest_failed_build.build_log) if latest_failed_build else None,
    )

@app.put("/api/projects/{project_id}/source", response_model=SourceConfig)
async def update_source_config(project_id: int, config: SourceConfigUpdate, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    project = db.query(models.Project).filter(models.Project.id == project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    if not check_project_access(project, current_user):
        raise HTTPException(status_code=403, detail="Access denied")

    db_source = db.query(models.SourceConfig).filter(models.SourceConfig.project_id == project_id).first()
    if not db_source:
        raise HTTPException(status_code=404, detail="Source config not found")

    # Connection settings
    if config.host is not None:
        db_source.host = config.host
    if config.username is not None:
        db_source.username = config.username
    if config.password is not None:
        db_source.password = config.password
    if config.ssh_key_path is not None:
        db_source.ssh_key_path = config.ssh_key_path
    if config.path is not None:
        db_source.path = config.path
        # Clear file selections when path changes
        db_source.include_patterns = []

    # File selection
    if config.include_patterns is not None:
        db_source.include_patterns = config.include_patterns
    if config.exclude_patterns is not None:
        db_source.exclude_patterns = config.exclude_patterns
    if config.pre_fetch_script is not None:
        db_source.pre_fetch_script = config.pre_fetch_script
    if config.post_build_script is not None:
        db_source.post_build_script = config.post_build_script
    if config.remote_command is not None:
        db_source.remote_command = config.remote_command

    if config.build_env is not None:
        _validate_build_env(config.build_env)
        if config.build_env == {}:
            db_source.build_env = {}
        else:
            current = dict(db_source.build_env or {})
            for k, v in config.build_env.items():
                if v is None:
                    current.pop(k, None)
                else:
                    current[k] = v
            db_source.build_env = current

    db.commit()
    db.refresh(db_source)
    return db_source

@app.put("/api/projects/{project_id}/build-config", response_model=BuildConfig)
async def update_build_config(project_id: int, config: BuildConfig, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    project = db.query(models.Project).filter(models.Project.id == project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    if not check_project_access(project, current_user):
        raise HTTPException(status_code=403, detail="Access denied")

    db_build_config = db.query(models.BuildConfig).filter(models.BuildConfig.project_id == project_id).first()

    # Create if not exists
    if not db_build_config:
        db_build_config = models.BuildConfig(project_id=project_id)
        db.add(db_build_config)

    # Only apply fields that were actually present in the request body, so
    # partial PUTs don't silently reset list/bool fields to Pydantic defaults.
    fields_set = config.model_fields_set

    if "spec_template" in fields_set:
        db_build_config.spec_template = config.spec_template
    if "version" in fields_set:
        db_build_config.version = config.version
    if "release" in fields_set:
        db_build_config.release = config.release
    if "build_arch" in fields_set:
        db_build_config.build_arch = config.build_arch
    if "build_requires" in fields_set:
        db_build_config.build_requires = config.build_requires
    if "auto_increment_release" in fields_set:
        db_build_config.auto_increment_release = config.auto_increment_release
    if "file_mappings" in fields_set:
        db_build_config.file_mappings = config.file_mappings

    # RPM package name override
    if "rpm_name" in fields_set:
        db_build_config.rpm_name = config.rpm_name or None

    # Advanced naming options
    if "use_extra_name_vars" in fields_set:
        db_build_config.use_extra_name_vars = config.use_extra_name_vars
    if "timestamp_format" in fields_set:
        db_build_config.timestamp_format = config.timestamp_format
    if "extra_vars_target" in fields_set:
        db_build_config.extra_vars_target = config.extra_vars_target

    # Raw spec mode
    if "use_raw_spec" in fields_set:
        db_build_config.use_raw_spec = config.use_raw_spec

    # Inject changelog in raw mode
    if "inject_changelog" in fields_set:
        db_build_config.inject_changelog = config.inject_changelog

    # Handle target_distros: update project_distributions
    if "target_distros" in fields_set:
        from sqlalchemy import delete
        db.execute(delete(models.project_distributions).where(
            models.project_distributions.c.project_id == project_id
        ))
        for distro_id in config.target_distros:
            db.execute(models.project_distributions.insert().values(
                project_id=project_id,
                distribution_id=distro_id
            ))

    db.commit()
    db.refresh(db_build_config)
    db.refresh(project)

    return BuildConfig(
        spec_template=db_build_config.spec_template,
        version=db_build_config.version,
        release=db_build_config.release,
        build_arch=db_build_config.build_arch,
        target_distros=[d.id for d in project.distributions],
        build_requires=db_build_config.build_requires,
        auto_increment_release=db_build_config.auto_increment_release,
        file_mappings=db_build_config.file_mappings or [],
        rpm_name=db_build_config.rpm_name,
        use_extra_name_vars=db_build_config.use_extra_name_vars,
        timestamp_format=db_build_config.timestamp_format or "%y%m%d%H%M",
        extra_vars_target=db_build_config.extra_vars_target or "name",
        use_raw_spec=db_build_config.use_raw_spec,
        inject_changelog=db_build_config.inject_changelog or False,
    )

@app.get("/api/projects/{project_id}/files")
async def list_project_files(project_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    """
    List files in the project's source root directory using saved credentials.
    """
    project = db.query(models.Project).filter(models.Project.id == project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    if not check_project_access(project, current_user):
        raise HTTPException(status_code=403, detail="Access denied")

    db_source = db.query(models.SourceConfig).filter(models.SourceConfig.project_id == project_id).first()
    if not db_source:
        raise HTTPException(status_code=404, detail="Source config not found")

    ssh = SSHService()
    try:
        success, message = ssh.connect(db_source.host, db_source.username, db_source.password, db_source.ssh_key_path)
        if not success:
            raise HTTPException(status_code=400, detail=f"Connection failed: {message}")

        path_to_list = db_source.path
        files = ssh.list_files(path_to_list)
        
        path_name = path_to_list.split('/')[-1] if path_to_list else "root"
        
        tree = {
            "name": path_name or "root",
            "type": "directory",
            "path": path_to_list,
            "children": files
        }
        return tree
    except Exception as e:
         raise HTTPException(status_code=500, detail=str(e))
    finally:
        ssh.close()

@app.post("/api/projects/{project_id}/files/browse")
async def browse_project_path(project_id: int, req: BrowseRequest, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    """
    List files in a specific subdirectory for a project.
    """
    project = db.query(models.Project).filter(models.Project.id == project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    if not check_project_access(project, current_user):
        raise HTTPException(status_code=403, detail="Access denied")

    db_source = db.query(models.SourceConfig).filter(models.SourceConfig.project_id == project_id).first()
    if not db_source:
        raise HTTPException(status_code=404, detail="Source config not found")

    ssh = SSHService()
    try:
        success, message = ssh.connect(db_source.host, db_source.username, db_source.password, db_source.ssh_key_path)
        if not success:
            raise HTTPException(status_code=400, detail=f"Connection failed: {message}")

        # Security check: Ensure req.path is within db_source.path? 
        # For now, we trust the authenticated user.
        
        files = ssh.list_files(req.path)
        return files
    except Exception as e:
         raise HTTPException(status_code=500, detail=str(e))
    finally:
        ssh.close()

@app.post("/api/projects/{project_id}/run-prefetch")
async def run_prefetch_script(project_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    project = db.query(models.Project).filter(models.Project.id == project_id).first()
    if not project or not check_project_access(project, current_user):
        raise HTTPException(status_code=404, detail="Project not found")

    db_source = db.query(models.SourceConfig).filter(models.SourceConfig.project_id == project_id).first()
    if not db_source or not db_source.pre_fetch_script:
        raise HTTPException(status_code=400, detail="No pre-fetch script configured")

    import shlex as _shlex
    build_env = db_source.build_env or {}
    env_prefix = "".join(
        f"export {k}={_shlex.quote(str(v))}\n"
        for k, v in build_env.items()
    )
    script = env_prefix + db_source.pre_fetch_script

    ssh = SSHService()
    try:
        success, message = ssh.connect(db_source.host, db_source.username, db_source.password, db_source.ssh_key_path)
        if not success:
            raise HTTPException(status_code=400, detail=f"Connection failed: {message}")

        timeout_s = (project.max_build_minutes or 15) * 60
        try:
            code, out, err = await asyncio.wait_for(
                asyncio.to_thread(ssh.execute_command, script, cwd=db_source.path),
                timeout=timeout_s,
            )
        except asyncio.TimeoutError:
            raise HTTPException(status_code=504, detail=f"Pre-fetch script timed out after {timeout_s}s")

        return {
            "exit_code": code,
            "stdout": out,
            "stderr": err,
            "success": code == 0
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        ssh.close()

@app.post("/api/source/connect")
async def test_connection(req: ConnectionRequest, current_user: models.User = Depends(get_current_user)):
    """
    Connects to the remote server and lists files in the specified path.
    """
    ssh = SSHService()
    try:
        success, message = ssh.connect(req.host, req.username, req.password, req.ssh_key)
        if not success:
            raise HTTPException(status_code=400, detail=message)
        
        # If connection successful, list files to prove it works
        path_to_list = req.path if req.path else "."
        files = ssh.list_files(path_to_list)
        
        # Convert flat list to tree structure expected by frontend
        # Handle case where req.path might be None or empty for split()
        path_name = path_to_list.split('/')[-1] if path_to_list else "root"
        
        tree = {
            "name": path_name or "root",
            "type": "directory",
            "path": path_to_list,
            "children": files
        }

        return {
            "status": "success", 
            "message": f"Connected to {req.username}@{req.host}",
            "files": tree
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        ssh.close()

@app.post("/api/source/browse")
async def browse_path(req: ConnectionRequest, current_user: models.User = Depends(get_current_user)):
    """
    List files in a specific path using provided credentials.
    Used for expanding directories in the file tree.
    """
    ssh = SSHService()
    try:
        success, message = ssh.connect(req.host, req.username, req.password, req.ssh_key)
        if not success:
            raise HTTPException(status_code=400, detail=message)
        
        path_to_list = req.path if req.path else "."
        files = ssh.list_files(path_to_list)
        return files 
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        ssh.close()

# ==================== ADMIN ENDPOINTS ====================

@app.get("/api/admin/users", response_model=List[User])
async def list_users(db: Session = Depends(get_db), current_user: models.User = Depends(get_current_admin)):
    """List all users (admin only)"""
    users = db.query(models.User).all()
    return users

@app.put("/api/admin/users/{user_id}", response_model=User)
async def update_user(user_id: int, user_update: UserUpdate, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_admin)):
    """Update a user's status or role (admin only)"""
    user = db.query(models.User).filter(models.User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    # Prevent admin from deactivating themselves
    if user.id == current_user.id and user_update.is_active == False:
        raise HTTPException(status_code=400, detail="Cannot deactivate your own account")

    # Prevent removing last admin
    if user.id == current_user.id and user_update.role and user_update.role != "admin":
        admin_count = db.query(models.User).filter(models.User.role == "admin").count()
        if admin_count <= 1:
            raise HTTPException(status_code=400, detail="Cannot remove the last admin")

    if user_update.is_active is not None:
        user.is_active = user_update.is_active
    if user_update.role is not None:
        user.role = user_update.role

    db.commit()
    db.refresh(user)
    return user

@app.get("/api/admin/settings", response_model=SystemSettingsResponse)
async def get_admin_settings(db: Session = Depends(get_db), current_user: models.User = Depends(get_current_admin)):
    """Get system settings (admin only)"""
    allow_reg = get_system_setting(db, "allow_registration", "true")
    return {"allow_registration": allow_reg.lower() == "true"}

@app.put("/api/admin/settings", response_model=SystemSettingsResponse)
async def update_admin_settings(settings: SystemSettingsResponse, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_admin)):
    """Update system settings (admin only)"""
    set_system_setting(db, "allow_registration", str(settings.allow_registration).lower())
    return settings

@app.get("/api/admin/ldap", response_model=LdapSettingsSchema)
async def get_ldap_settings(db: Session = Depends(get_db), current_user: models.User = Depends(get_current_admin)):
    """Get LDAP configuration (admin only)"""
    cfg = db.query(models.LdapSettings).filter(models.LdapSettings.id == 1).first()
    if not cfg:
        return LdapSettingsSchema()
    return LdapSettingsSchema(
        enabled=cfg.enabled,
        server_url=cfg.server_url,
        base_dn=cfg.base_dn,
        user_attr=cfg.user_attr or "uid",
        bind_dn_template=cfg.bind_dn_template,
        bind_dn=cfg.bind_dn,
        bind_password=cfg.bind_password,
        required_group_dn=cfg.required_group_dn,
        admin_group_dn=cfg.admin_group_dn,
        tls_verify=cfg.tls_verify if cfg.tls_verify is not None else True,
    )


@app.put("/api/admin/ldap", response_model=LdapSettingsSchema)
async def update_ldap_settings(data: LdapSettingsSchema, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_admin)):
    """Update LDAP configuration (admin only)"""
    cfg = db.query(models.LdapSettings).filter(models.LdapSettings.id == 1).first()
    if not cfg:
        cfg = models.LdapSettings(id=1)
        db.add(cfg)
    cfg.enabled = data.enabled
    cfg.server_url = data.server_url
    cfg.base_dn = data.base_dn
    cfg.user_attr = data.user_attr
    cfg.bind_dn_template = data.bind_dn_template
    cfg.bind_dn = data.bind_dn
    if data.bind_password is not None:
        cfg.bind_password = data.bind_password
    cfg.required_group_dn = data.required_group_dn
    cfg.admin_group_dn = data.admin_group_dn
    cfg.tls_verify = data.tls_verify
    db.commit()
    db.refresh(cfg)
    return data


@app.post("/api/admin/ldap/test")
async def test_ldap_settings(req: LdapTestRequest, current_user: models.User = Depends(get_current_admin)):
    """Test LDAP connectivity without saving (admin only)"""
    result = _ldap_test_connection(req.server_url, req.bind_dn, req.bind_password, req.tls_verify)
    return result


@app.get("/api/settings/registration")
async def check_registration_allowed(db: Session = Depends(get_db)):
    """Public endpoint to check if registration is allowed"""
    # Check if any users exist
    user_count = db.query(models.User).count()
    if user_count == 0:
        # First user can always register
        return {"allowed": True, "first_user": True}

    allow_reg = get_system_setting(db, "allow_registration", "true")
    return {"allowed": allow_reg.lower() == "true", "first_user": False}

# Mount Static Files (Frontend)
# Moved to end of file to ensure API routes are matched first

# Find dist directory
dist_dir = None
# Check common locations relative to backend/
possible_dirs = ["../frontend/dist", "../frontend", "frontend/dist", "../dist", "dist"]
for d in possible_dirs:
    if os.path.exists(d):
        dist_dir = d
        break

if dist_dir:
    # 1. Mount assets explicitly to allow direct access
    assets_dir = os.path.join(dist_dir, "assets")
    if os.path.exists(assets_dir):
        app.mount("/assets", StaticFiles(directory=assets_dir), name="assets")

    # 2. Catch-all route for SPA (Single Page Application)
    # Serves index.html for any path not matched by API or assets,
    # allowing React Router to handle the routing client-side.
    @app.get("/{full_path:path}")
    async def serve_spa(full_path: str):
        # Allow serving other static files in root (e.g. vite.svg, favicon.ico)
        file_path = os.path.join(dist_dir, full_path)
        if os.path.exists(file_path) and os.path.isfile(file_path):
            return FileResponse(file_path)
            
        # Fallback to index.html
        return FileResponse(os.path.join(dist_dir, "index.html"))
