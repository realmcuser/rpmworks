from sqlalchemy import Column, Integer, String, Text, ForeignKey, JSON, DateTime, Boolean, Table
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func
from database import Base

project_distributions = Table(
    'project_distributions', Base.metadata,
    Column('project_id', Integer, ForeignKey('projects.id', ondelete='CASCADE'), primary_key=True),
    Column('distribution_id', String, ForeignKey('distributions.id', ondelete='CASCADE'), primary_key=True)
)

class ProjectGroup(Base):
    __tablename__ = "project_groups"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, unique=True, nullable=False)
    sort_order = Column(Integer, default=0, nullable=False)

class ProjectGroupMembership(Base):
    __tablename__ = "project_group_memberships"

    project_id = Column(Integer, ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True)
    group_id = Column(Integer, ForeignKey("project_groups.id", ondelete="CASCADE"), primary_key=True)
    group_order = Column(Integer, default=0, nullable=False)

class Project(Base):
    __tablename__ = "projects"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, unique=True, index=True, nullable=False)
    description = Column(Text, nullable=True)
    status = Column(String, default="pending") # pending, building, success, failed
    last_build = Column(String, nullable=True) # Timestamp or description string
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    max_builds = Column(Integer, default=10)
    notes = Column(Text, nullable=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True)  # Project owner
    project_group_id = Column(Integer, ForeignKey("project_groups.id", ondelete="SET NULL"), nullable=True)
    group_order = Column(Integer, default=0, nullable=False)
    cron_schedule = Column(String, nullable=True)  # cron expression (null = disabled)
    cron_last_run = Column(DateTime(timezone=True), nullable=True)
    max_build_minutes = Column(Integer, default=15, nullable=False, server_default="15")

    # Relationships
    owner = relationship("User", back_populates="projects")
    source_config = relationship("SourceConfig", back_populates="project", uselist=False, cascade="all, delete-orphan")
    build_config = relationship("BuildConfig", back_populates="project", uselist=False, cascade="all, delete-orphan")
    builds = relationship("Build", back_populates="project", cascade="all, delete-orphan")
    deployment_targets = relationship("DeploymentTarget", back_populates="project", cascade="all, delete-orphan")
    distributions = relationship("Distribution", secondary=project_distributions)
    group_memberships = relationship("ProjectGroupMembership", cascade="all, delete-orphan", foreign_keys="ProjectGroupMembership.project_id")

class SourceConfig(Base):
    __tablename__ = "source_configs"

    id = Column(Integer, primary_key=True, index=True)
    project_id = Column(Integer, ForeignKey("projects.id"), nullable=False)
    
    host = Column(String, nullable=False)
    username = Column(String, nullable=False)
    password = Column(String, nullable=True) # Storing plain text for prototype simplicity, should be encrypted/vaulted in prod
    ssh_key_path = Column(String, nullable=True)
    path = Column(String, nullable=False)
    include_patterns = Column(JSON, default=list) # List of paths to include
    exclude_patterns = Column(JSON, default=list) # List of patterns to exclude
    pre_fetch_script = Column(String, nullable=True) # Script to run on remote BEFORE fetching files (e.g. create tar.gz)
    post_build_script = Column(String, nullable=True) # Script to run on remote AFTER successful build (e.g. create git tag)
    remote_command = Column(String, nullable=True) # Command to run on remote to get version/tag string
    build_env = Column(JSON, nullable=True) # Project-level env vars injected into pre_fetch and post_build scripts

    project = relationship("Project", back_populates="source_config")

class BuildConfig(Base):
    __tablename__ = "build_configs"

    id = Column(Integer, primary_key=True, index=True)
    project_id = Column(Integer, ForeignKey("projects.id"), nullable=False)
    spec_template = Column(Text, nullable=True)
    version = Column(String, nullable=True)
    release = Column(String, nullable=True)
    build_arch = Column(String, default='x86_64')
    target_distro = Column(String, default='almalinux:9')
    build_requires = Column(JSON, nullable=True)
    rpmbuild_opts = Column(JSON, nullable=True)
    auto_increment_release = Column(Boolean, default=False)
    file_mappings = Column(JSON, default=list) # List of { source, target, mode, type, owner, group }
    
    # RPM package name (overrides project.name in spec; must be valid RPM name)
    rpm_name = Column(String, nullable=True)

    # Advanced naming options
    use_extra_name_vars = Column(Boolean, default=False)
    timestamp_format = Column(String, default="%y%m%d%H%M") # e.g. 2512191700
    extra_vars_target = Column(String, default="name")  # "name" or "version"

    # Raw spec mode - use spec template as-is without auto-injection of %install/%files
    use_raw_spec = Column(Boolean, default=False)

    # Inject managed %changelog in raw mode (strips existing %changelog from spec)
    inject_changelog = Column(Boolean, default=False)

    project = relationship("Project", back_populates="build_config")

class Build(Base):
    __tablename__ = "builds"

    id = Column(Integer, primary_key=True, index=True)
    project_id = Column(Integer, ForeignKey("projects.id"), nullable=False)
    build_number = Column(Integer)
    version = Column(String, nullable=True)
    status = Column(String, default="pending") # pending, running, success, failed, warning
    build_log = Column(Text, nullable=True)
    rpm_files = Column(JSON, nullable=True)
    target_distro = Column(String, nullable=True)
    started_at = Column(String, nullable=True)
    completed_at = Column(String, nullable=True)
    changelog_message = Column(Text, nullable=True)
    build_evr = Column(String, nullable=True)
    triggered_by = Column(String, nullable=True)  # username or "scheduled"
    trigger_group_id = Column(Integer, nullable=True)  # group id if started via group build

    project = relationship("Project", back_populates="builds")
    deployments = relationship("Deployment", back_populates="build", cascade="all, delete-orphan")

class User(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True)
    username = Column(String, unique=True, index=True, nullable=False)
    hashed_password = Column(String, nullable=False)
    is_active = Column(Boolean, default=True)
    role = Column(String, default="user") # admin, user
    auth_source = Column(String, default="local")  # local, ldap

    # Relationships
    projects = relationship("Project", back_populates="owner")


class LdapSettings(Base):
    __tablename__ = "ldap_settings"

    id = Column(Integer, primary_key=True, default=1)
    enabled = Column(Boolean, default=False)
    server_url = Column(String, nullable=True)
    base_dn = Column(String, nullable=True)
    user_attr = Column(String, default="uid")
    bind_dn_template = Column(String, nullable=True)  # e.g. uid={username},cn=users,cn=accounts,dc=...
    bind_dn = Column(String, nullable=True)            # optional service account for group lookups
    bind_password = Column(String, nullable=True)
    required_group_dn = Column(String, nullable=True)
    admin_group_dn = Column(String, nullable=True)
    tls_verify = Column(Boolean, default=True)

class Distribution(Base):
    __tablename__ = "distributions"

    id = Column(String, primary_key=True) # e.g. "almalinux:9"
    name = Column(String, nullable=False) # e.g. "AlmaLinux 9"
    dist_suffix = Column(String, nullable=True) # e.g. ".el9"

class Repository(Base):
    __tablename__ = "repositories"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, unique=True, nullable=False)
    repo_type = Column(String, default="ssh")  # "ssh" or "github_releases"
    host = Column(String, nullable=True)
    username = Column(String, nullable=True)
    password = Column(String, nullable=True)
    ssh_key_path = Column(String, nullable=True)
    description = Column(String, nullable=True)
    github_repo = Column(String, nullable=True)  # e.g. "realmcuser/cockpit-nspawn"
    github_downloads = Column(Integer, default=0)  # Accumulated download count across releases

    deployments = relationship("Deployment", back_populates="repository", cascade="all, delete-orphan")
    project_targets = relationship("DeploymentTarget", back_populates="repository", cascade="all, delete-orphan")
    paths = relationship("RepositoryPath", back_populates="repository", cascade="all, delete-orphan")

class DeploymentTarget(Base):
    __tablename__ = "deployment_targets"
    
    id = Column(Integer, primary_key=True, index=True)
    project_id = Column(Integer, ForeignKey("projects.id"), nullable=False)
    repository_id = Column(Integer, ForeignKey("repositories.id"), nullable=False)
    
    auto_publish = Column(Boolean, default=False)
    run_createrepo = Column(Boolean, default=False)
    custom_path = Column(String, nullable=True)
    
    project = relationship("Project", back_populates="deployment_targets")
    repository = relationship("Repository", back_populates="project_targets")

class Deployment(Base):
    __tablename__ = "deployments"

    id = Column(Integer, primary_key=True, index=True)
    build_id = Column(Integer, ForeignKey("builds.id"), nullable=False)
    repository_id = Column(Integer, ForeignKey("repositories.id"), nullable=False)
    status = Column(String, default="pending")
    deployed_at = Column(String, nullable=True)
    log = Column(Text, nullable=True)

    build = relationship("Build", back_populates="deployments")
    repository = relationship("Repository", back_populates="deployments")

class RepositoryPath(Base):
    __tablename__ = "repository_paths"

    id = Column(Integer, primary_key=True, index=True)
    repository_id = Column(Integer, ForeignKey("repositories.id", ondelete="CASCADE"), nullable=False)
    distribution_id = Column(String, ForeignKey("distributions.id", ondelete="CASCADE"), nullable=False)
    base_path = Column(String, nullable=False)

    repository = relationship("Repository", back_populates="paths")
    distribution = relationship("Distribution")

class SystemSettings(Base):
    __tablename__ = "system_settings"

    id = Column(Integer, primary_key=True, index=True)
    key = Column(String, unique=True, nullable=False)
    value = Column(String, nullable=True)


class ReleaseGroup(Base):
    __tablename__ = "release_groups"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, unique=True, nullable=False)
    bundle_package_name = Column(String, nullable=False)
    anchor_project_id = Column(Integer, ForeignKey("projects.id", ondelete="RESTRICT"), nullable=False)
    devel_repository_id = Column(Integer, ForeignKey("repositories.id", ondelete="RESTRICT"), nullable=False)
    stable_repository_id = Column(Integer, ForeignKey("repositories.id", ondelete="RESTRICT"), nullable=False)
    target_distribution_id = Column(String, ForeignKey("distributions.id", ondelete="RESTRICT"), nullable=False)

    anchor_project = relationship("Project", foreign_keys=[anchor_project_id])
    devel_repository = relationship("Repository", foreign_keys=[devel_repository_id])
    stable_repository = relationship("Repository", foreign_keys=[stable_repository_id])
    target_distribution = relationship("Distribution", foreign_keys=[target_distribution_id])
    members = relationship("ReleaseGroupMember", cascade="all, delete-orphan")
    releases = relationship("Release", cascade="all, delete-orphan", back_populates="release_group")


class ReleaseGroupMember(Base):
    __tablename__ = "release_group_members"

    release_group_id = Column(Integer, ForeignKey("release_groups.id", ondelete="CASCADE"), primary_key=True)
    project_id = Column(Integer, ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True)

    project = relationship("Project")


class Release(Base):
    __tablename__ = "releases"

    id = Column(Integer, primary_key=True, index=True)
    release_group_id = Column(Integer, ForeignKey("release_groups.id", ondelete="CASCADE"), nullable=False)
    version = Column(String, nullable=False)
    release_str = Column(String, nullable=False)
    channel = Column(String, nullable=False, default="devel")  # 'devel' or 'stable'
    bundle_rpm_filename = Column(String, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    created_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    promoted_at = Column(DateTime(timezone=True), nullable=True)
    promoted_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)

    release_group = relationship("ReleaseGroup", back_populates="releases")
    created_by = relationship("User", foreign_keys=[created_by_user_id])
    promoted_by = relationship("User", foreign_keys=[promoted_by_user_id])
    locked_builds = relationship("ReleaseBuild", cascade="all, delete-orphan", back_populates="release")
    events = relationship("ReleaseEvent", cascade="all, delete-orphan", back_populates="release")


class ReleaseBuild(Base):
    __tablename__ = "release_builds"

    id = Column(Integer, primary_key=True, index=True)
    release_id = Column(Integer, ForeignKey("releases.id", ondelete="CASCADE"), nullable=False)
    project_id = Column(Integer, ForeignKey("projects.id"), nullable=False)
    build_id = Column(Integer, ForeignKey("builds.id"), nullable=False)
    rpm_evr = Column(String, nullable=False)
    rpm_filenames = Column(JSON, nullable=False)  # list of basenames

    release = relationship("Release", back_populates="locked_builds")
    project = relationship("Project")
    build = relationship("Build")


class ReleaseEvent(Base):
    __tablename__ = "release_events"

    id = Column(Integer, primary_key=True, index=True)
    release_id = Column(Integer, ForeignKey("releases.id", ondelete="CASCADE"), nullable=False)
    action = Column(String, nullable=False)  # 'created', 'promoted', 'reverted'
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    timestamp = Column(DateTime(timezone=True), server_default=func.now())
    detail = Column(JSON, nullable=True)

    release = relationship("Release", back_populates="events")
    user = relationship("User")
