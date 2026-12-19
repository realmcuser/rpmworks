import os
import subprocess
import shutil
import time
import re
import hashlib
import fcntl
import threading
import shlex
from typing import List
from models import Project, BuildConfig, Build, Distribution
from services.ssh_service import SSHService


class BuildCancelled(Exception):
    pass

BUILD_ROOT = os.getenv("WORKSPACE_DIR", os.path.abspath("build-workspace"))


def parse_rpm_filename(filename):
    """Split '<name>-<version>-<release>.<arch>.rpm' into (name, version, release, arch).
    Returns None if the filename doesn't follow rpmbuild's default naming."""
    base = os.path.basename(filename)
    if not base.endswith(".rpm"):
        return None
    parts = base[:-4].rsplit(".", 1)
    if len(parts) != 2:
        return None
    nvr, arch = parts
    nvr_parts = nvr.rsplit("-", 2)
    if len(nvr_parts) != 3:
        return None
    name, version, release = nvr_parts
    return name, version, release, arch


def _pick_main_rpm(rpm_files, expected_name=None):
    """Pick the main package among built RPMs: exact name match first, otherwise the
    first file that isn't a debuginfo/debugsource subpackage."""
    candidates = [f for f in rpm_files if parse_rpm_filename(f)]
    if expected_name:
        for f in candidates:
            if parse_rpm_filename(f)[0] == expected_name:
                return f
    for f in candidates:
        name = parse_rpm_filename(f)[0]
        if not (name.endswith("-debuginfo") or name.endswith("-debugsource")):
            return f
    return candidates[0] if candidates else None


def evr_from_rpm_files(rpm_files, expected_name=None):
    """Return '<version>-<release>' of the main package among the built RPM files,
    read from the RPM header (falls back to the filename). None if undeterminable."""
    main_rpm = _pick_main_rpm(rpm_files or [], expected_name)
    if not main_rpm:
        return None
    if os.path.exists(main_rpm):
        try:
            r = subprocess.run(
                ["rpm", "-qp", "--nosignature", "--nodigest", "--qf", "%{VERSION}-%{RELEASE}", main_rpm],
                capture_output=True, text=True, timeout=30
            )
            if r.returncode == 0 and r.stdout.strip():
                return r.stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            pass
    parsed = parse_rpm_filename(main_rpm)
    return f"{parsed[1]}-{parsed[2]}"


def _spec_field(spec_text, field):
    """Read the value of a top-level spec tag (e.g. Version, Release), or None."""
    m = re.search(rf"^{field}:\s*(\S.*?)\s*$", spec_text or "", flags=re.MULTILINE)
    return m.group(1) if m else None

class RPMWorks:
    def __init__(self):
        os.makedirs(BUILD_ROOT, exist_ok=True)

    def _build_changelog_section(self, current_date, current_evr, current_message, history):
        lines = ["%changelog"]
        lines.append(f"* {current_date} RPMWorks <builder@example.com> - {current_evr}")
        lines.append(f"- {(current_message or 'Build via RPMWorks').strip()}")
        for entry in history:
            lines.append("")
            lines.append(f"* {entry['date']} RPMWorks <builder@example.com> - {entry['evr']}")
            lines.append(f"- {(entry['message'] or 'Build via RPMWorks').strip()}")
        return "\n".join(lines)

    def _prepare_directory(self, build_id):
        path = os.path.join(BUILD_ROOT, str(build_id))
        if os.path.exists(path):
            shutil.rmtree(path)
        
        # Create standard RPM build structure
        for d in ['BUILD', 'RPMS', 'SOURCES', 'SPECS', 'SRPMS', 'src']:
            os.makedirs(os.path.join(path, d), exist_ok=True)
            
        return path

    def _generate_spec_file(self, project: Project, build_config: BuildConfig, build_dir: str, name_suffix: str = "", dist_suffix: str = "", remote_val: str = "", ts_val: str = "", changelog_message: str = "", changelog_history: list = None):
        # Use rpm_name if set, otherwise fall back to project.name
        effective_name = build_config.rpm_name or project.name
        spec_path = os.path.join(build_dir, 'SPECS', f"{effective_name}.spec")

        # RAW SPEC MODE: Use spec template as-is without any auto-injection
        # But still apply version/release from UI fields, name_suffix and dist_suffix
        if build_config.use_raw_spec and build_config.spec_template:
            spec_content = build_config.spec_template

            # Pre-build EVR estimate for changelog injection. The authoritative EVR is
            # read from the built RPM after rpmbuild (see evr_from_rpm_files).
            raw_ver = build_config.version or _spec_field(spec_content, 'Version') or '1.0.0'
            raw_rel = build_config.release or _spec_field(spec_content, 'Release') or '1'
            if remote_val or ts_val:
                raw_ver = raw_ver.replace("%(remote)", remote_val).replace("%(timestamp)", ts_val)
                raw_rel = raw_rel.replace("%(remote)", remote_val).replace("%(timestamp)", ts_val)
            if "%(?dist)" in raw_rel and dist_suffix:
                raw_rel = raw_rel.replace("%(?dist)", dist_suffix)
            build_evr = f"{raw_ver}-{raw_rel}"

            # Apply rpm_name override if set
            if build_config.rpm_name:
                spec_content = re.sub(r"^(Name:\s*).*$", f"Name:           {build_config.rpm_name}", spec_content, flags=re.MULTILINE)

            # Apply version from UI field
            if build_config.version:
                spec_content = re.sub(r"^(Version:\s*).*$", f"Version:        {raw_ver}", spec_content, flags=re.MULTILINE)

            # Apply release from UI field (with %(?dist) replacement)
            if build_config.release:
                spec_content = re.sub(r"^(Release:\s*).*$", f"Release:        {raw_rel}", spec_content, flags=re.MULTILINE)

            # Apply name suffix (from remote command + timestamp)
            if name_suffix:
                spec_content = re.sub(r"^(Name:\s*)(.*)$", f"\\1\\2{name_suffix}", spec_content, flags=re.MULTILINE)

            # Inject managed %changelog if enabled
            if build_config.inject_changelog:
                spec_content = re.sub(r'\n%changelog\b.*', '', spec_content, flags=re.DOTALL).rstrip()
                changelog = self._build_changelog_section(
                    time.strftime("%a %b %d %Y"), build_evr, changelog_message, changelog_history or []
                )
                spec_content += "\n\n" + changelog + "\n"

            with open(spec_path, 'w') as f:
                f.write(spec_content)
            return spec_path, build_evr

        # Default mappings to file list if empty (fallback)
        mappings = build_config.file_mappings
        install_cmds = []
        files_list = []
        
        if not mappings and project.source_config.include_patterns:
            # Fallback: Just copy everything to /opt/<project_name>
            for pattern in project.source_config.include_patterns:
                # Naive assumption: pattern is a file or dir name
                # FIX: Create parent directory first!
                target_dir = f"/opt/{project.name}"
                pattern_in_sources = pattern.lstrip('/') if os.path.isabs(pattern) else pattern
                install_cmds.append(f"mkdir -p %{{buildroot}}{target_dir} && cp -r %{{_sourcedir}}/{pattern_in_sources} %{{buildroot}}{target_dir}/")
                files_list.append(f"{target_dir}/{os.path.basename(pattern)}")
        
        else:
            # Use mappings
            for m in mappings:
                src = m.get('source')
                tgt = m.get('target')
                mode = m.get('mode', '0644')
                
                # For directory entries: just create the directory, no file to copy.
                # The user may add these to create empty dirs in the installed system.
                if m.get('type') == 'dir':
                    install_cmds.append(f"mkdir -p %{{buildroot}}{tgt}")
                else:
                    # Absolute source paths are stored in SOURCES as basename only
                    # e.g. /etc/cron.d/nordsend -> SOURCES/nordsend
                    src_in_sources = os.path.basename(src) if os.path.isabs(src) else src
                    cmd = f"mkdir -p $(dirname %{{buildroot}}{tgt}) && cp -r %{{_sourcedir}}/{src_in_sources} %{{buildroot}}{tgt}"
                    install_cmds.append(cmd)
                
                # Generate %files entry
                # %attr(mode, user, group) target
                attr = f"%attr({mode}, {m.get('user', 'root')}, {m.get('group', 'root')})"
                
                type_flag = ""
                if m.get('type') == 'config': type_flag = "%config "
                elif m.get('type') == 'config_noreplace': type_flag = "%config(noreplace) "
                elif m.get('type') == 'doc': type_flag = "%doc "
                elif m.get('type') == 'license': type_flag = "%license "
                elif m.get('type') == 'dir': type_flag = "%dir "
                
                files_list.append(f"{attr} {type_flag}{tgt}")

        # Use Template from DB or Fallback
        template = build_config.spec_template

        # Prepare Version and Release values (UI fields first, then the template's own tags)
        ver_val = build_config.version or _spec_field(template, 'Version') or '1.0.0'
        rel_val = build_config.release or _spec_field(template, 'Release') or '1'
        # Replace dynamic placeholders in version/release
        if remote_val or ts_val:
            ver_val = ver_val.replace("%(remote)", remote_val).replace("%(timestamp)", ts_val)
            rel_val = rel_val.replace("%(remote)", remote_val).replace("%(timestamp)", ts_val)
        if "%(?dist)" in rel_val:
            rel_val = rel_val.replace("%(?dist)", dist_suffix)
        
        if not template or not template.strip():
            # Basic Spec Template (Fallback)
            changelog_section = self._build_changelog_section(
                time.strftime("%a %b %d %Y"), f"{ver_val}-{rel_val}", changelog_message, changelog_history or []
            )
            template = f"""
Name:           {effective_name}
Version:        {ver_val}
Release:        {rel_val}
Summary:        {project.description or 'Auto-generated RPM package'}
License:        Proprietary
BuildArch:      {build_config.build_arch}

%description
{project.description or 'No description'}

%prep
# No prep needed as we put sources directly in SOURCES

%build
# Nothing to build, just copying files

%install
rm -rf %{{buildroot}}
# --- AUTOMATIC INSTALL START ---
# --- AUTOMATIC INSTALL END ---

%files
# --- AUTOMATIC FILES START ---
# --- AUTOMATIC FILES END ---

{changelog_section}
"""
        else:
            # Update Version and Release in existing template
            # Look for "Version: ..." and "Release: ..." lines
            if build_config.rpm_name:
                template = re.sub(r"^(Name:\s*).*$", f"Name:           {build_config.rpm_name}", template, flags=re.MULTILINE)

            if build_config.version:
                template = re.sub(r"^(Version:\s*).*$", f"Version:        {ver_val}", template, flags=re.MULTILINE)

            if build_config.release:
                template = re.sub(r"^(Release:\s*).*$", f"Release:        {rel_val}", template, flags=re.MULTILINE)

            # Replace %changelog with a fully managed section
            changelog_section = self._build_changelog_section(
                time.strftime("%a %b %d %Y"), f"{ver_val}-{rel_val}", changelog_message, changelog_history or []
            )
            if "%changelog" in template:
                template = re.sub(r'\n%changelog\b.*', '', template, flags=re.DOTALL).rstrip()
                template += "\n\n" + changelog_section + "\n"
            else:
                template += "\n\n" + changelog_section + "\n"

        if name_suffix:
            # We need to append the suffix to the Name field in the spec file
            # Look for "Name: ..."
            template = re.sub(r"^(Name:\s*)(.*)$", f"\\1\\2{name_suffix}", template, flags=re.MULTILINE)

        # Helper to ensure placeholders exist in user template
        if "%install" in template and "# --- AUTOMATIC INSTALL START ---" not in template:
             # Heuristic: If rm -rf %{buildroot} exists, inject AFTER it.
             # This prevents us from injecting code that gets immediately deleted.
             if "rm -rf %{buildroot}" in template:
                 # Replace the LAST occurrence to be safe? usually only one in install.
                 # Let's just replace the string.
                 template = template.replace("rm -rf %{buildroot}", "rm -rf %{buildroot}\n# --- AUTOMATIC INSTALL START ---")
             else:
                 # No clean command found, inject at start of section
                 template = template.replace("%install", "%install\n# --- AUTOMATIC INSTALL START ---")

        if "%files" in template and "# --- AUTOMATIC FILES START ---" not in template:
             template = template.replace("%files", "%files\n# --- AUTOMATIC FILES START ---")

        # Inject Install Commands
        install_script = "\n".join([f"{cmd}" for cmd in install_cmds])
        
        if "%install" in template:
            # Append to %install
            if "# --- AUTOMATIC INSTALL START ---" in template:
                 # Ensure we also have the END tag or just insert
                 template = template.replace("# --- AUTOMATIC INSTALL START ---", f"# --- AUTOMATIC INSTALL START ---\nmkdir -p %{{buildroot}}\n{install_script}")
            else:
                 # Should be caught by helper above, but fallback:
                 template = template.replace("%install", f"%install\nrm -rf %{{buildroot}}\nmkdir -p %{{buildroot}}\n{install_script}")
        else:
            # No %install section, append it
            template += f"\n\n%install\nrm -rf %{{buildroot}}\nmkdir -p %{{buildroot}}\n{install_script}"

        # Inject Files List
        files_script = "\n".join([f"{line}" for line in files_list])
        
        if "%files" in template:
             if "# --- AUTOMATIC FILES START ---" in template:
                 template = template.replace("# --- AUTOMATIC FILES START ---", f"# --- AUTOMATIC FILES START ---\n{files_script}")
             else:
                 template = template.replace("%files", f"%files\n{files_script}")
        else:
             template += f"\n\n%files\n{files_script}"

        spec_content = template
        with open(spec_path, 'w') as f:
            f.write(spec_content)

        build_evr = f"{ver_val}-{rel_val}"
        return spec_path, build_evr

    def start_build(self, build_id: int, project_id: int, SessionLocal, cancel_event=None, max_build_minutes: int = 15):
        db_session = SessionLocal()
        try:
            # Fetch existing build and project
            new_build = db_session.query(Build).filter(Build.id == build_id).first()
            project = db_session.query(Project).filter(Project.id == project_id).first()

            if not new_build:
                print(f"Build {build_id} not found.")
                return
            if not project:
                print(f"Project {project_id} not found for build.")
                return

            log = []
            build_start_time = time.time()

            def log_msg(msg):
                timestamp = time.strftime("%H:%M:%S")
                line = f"[{timestamp}] {msg}"
                print(line)
                log.append(line)
                new_build.build_log = "\n".join(log)
                db_session.commit()

            def check_cancel(phase=""):
                if cancel_event and cancel_event.is_set():
                    raise BuildCancelled(f"Cancelled by user{(' during ' + phase) if phase else ''}")
                elapsed = time.time() - build_start_time
                if elapsed > max_build_minutes * 60:
                    raise BuildCancelled(f"Build timed out after {max_build_minutes} minutes{(' during ' + phase) if phase else ''}")

            def ssh_exec_with_cancel(ssh_client, command, cwd, phase="", stream_log=False):
                """Run an SSH command in a daemon thread; poll cancel/timeout every 5 s.
                When stream_log=True, output is flushed to the build log in real time
                (useful for long-running scripts like pre-fetch). Returns (code, out, err).
                """
                holder = {}
                done_evt = threading.Event()
                pending = []
                pending_lock = threading.Lock()

                if stream_log:
                    def _on_chunk(text):
                        with pending_lock:
                            pending.append(text)

                    def _run():
                        try:
                            code, out = ssh_client.execute_command_streaming(command, cwd=cwd, on_chunk=_on_chunk)
                            holder['code'] = code
                            holder['out'] = out
                            holder['err'] = ''
                        except Exception as exc:
                            holder['error'] = str(exc)
                        finally:
                            done_evt.set()
                else:
                    def _run():
                        try:
                            code, out, err = ssh_client.execute_command(command, cwd=cwd)
                            holder['code'] = code
                            holder['out'] = out
                            holder['err'] = err
                        except Exception as exc:
                            holder['error'] = str(exc)
                        finally:
                            done_evt.set()

                t = threading.Thread(target=_run, daemon=True)
                t.start()
                while not done_evt.wait(timeout=5):
                    if stream_log:
                        with pending_lock:
                            batch = pending[:]
                            pending.clear()
                        if batch:
                            log_msg(''.join(batch).rstrip())
                    check_cancel(phase)

                # Final flush after command exits
                if stream_log:
                    with pending_lock:
                        batch = pending[:]
                    if batch:
                        log_msg(''.join(batch).rstrip())

                if 'error' in holder:
                    raise Exception(holder['error'])
                return holder['code'], holder['out'], holder['err']

            try:
                log_msg(f"Starting build for {project.name}...")

                
                # 2. Prepare Workspace
                build_dir = self._prepare_directory(new_build.id)
                log_msg(f"Workspace prepared at {build_dir}")
                
                # 3. Fetch Source
                ssh = SSHService()
                connected, msg = ssh.connect(
                    project.source_config.host,
                    project.source_config.username,
                    project.source_config.password,
                    project.source_config.ssh_key_path
                )
                
                if not connected:
                    raise Exception(f"SSH Connection failed: {msg}")

                log_msg(f"Connected to {project.source_config.host}.")

                # 3.1 Run pre-fetch script if configured
                if project.source_config.pre_fetch_script:
                    log_msg(f"Running pre-fetch script...")
                    cwd = project.source_config.path
                    build_env = project.source_config.build_env or {}
                    env_prefix = "".join(
                        f"export {k}={shlex.quote(str(v))}\n"
                        for k, v in build_env.items()
                    )
                    if build_env:
                        log_msg(f"Injecting build_env: {list(build_env.keys())}")
                    prefetch_cmd = env_prefix + project.source_config.pre_fetch_script
                    # stream_log=True: output flows to the build log in real time so we can
                    # see where the script gets stuck if it hangs.
                    code, out, err = ssh_exec_with_cancel(ssh, prefetch_cmd, cwd=cwd, phase="pre-fetch script", stream_log=True)

                    if code == 42:
                        log_msg("Pre-fetch script returned exit code 42 — nothing to do, skipping build.")
                        new_build.status = "skipped"
                        new_build.completed_at = time.strftime("%Y-%m-%d %H:%M:%S")
                        db_session.commit()
                        return
                    elif code != 0:
                        raise Exception(f"Pre-fetch script failed (exit code {code})")

                    log_msg("Pre-fetch script completed successfully.")

                log_msg("Downloading sources...")

                sources_dir = os.path.join(build_dir, 'SOURCES')

                ssh.fetch_paths(
                    project.source_config.include_patterns,
                    sources_dir,
                    project.source_config.path
                )
                ssh.close()
                log_msg("Source download complete.")
                
                # 3.5 Extra Name Variables (Remote Command & Timestamp)
                name_suffix = ""
                remote_val = ""
                ts_val = ""
                if project.build_config.use_extra_name_vars:
                    log_msg("Extra name variables enabled.")
                    extra_target = project.build_config.extra_vars_target or "name"
                    log_msg(f"Dynamic variables target: {extra_target}")

                    # Remote Command
                    if project.source_config.remote_command:
                        log_msg(f"Executing remote command: {project.source_config.remote_command}")
                        # Re-connect since we closed it (optimization: keep open?)
                        ssh = SSHService()
                        connected, msg = ssh.connect(
                            project.source_config.host,
                            project.source_config.username,
                            project.source_config.password,
                            project.source_config.ssh_key_path
                        )
                        if connected:
                            cwd = project.source_config.path
                            code, out, err = ssh_exec_with_cancel(ssh, project.source_config.remote_command, cwd=cwd, phase="remote command")
                            ssh.close()

                            if code == 0:
                                remote_val = out.strip()
                                log_msg(f"Remote command output: {remote_val}")
                            else:
                                log_msg(f"Remote command failed (code {code}): {err}")
                                raise Exception(f"Remote command failed: {err}")
                        else:
                             raise Exception(f"Could not connect for remote command: {msg}")

                    # Timestamp
                    fmt = project.build_config.timestamp_format or "%y%m%d%H%M"
                    ts_val = time.strftime(fmt)
                    log_msg(f"Timestamp generated: {ts_val}")

                    if extra_target == "name":
                        # Original behavior: append to package Name
                        parts = []
                        if remote_val: parts.append(remote_val)
                        if ts_val: parts.append(ts_val)

                        if parts:
                            name_suffix = "-" + "-".join(parts)
                            log_msg(f"Generated name suffix: {name_suffix}")
                    else:
                        # "version" mode: pass values for %(remote)/%(timestamp) placeholder replacement
                        log_msg(f"Will replace %(remote) and %(timestamp) placeholders in Version/Release")

                # Fetch dist_suffix from build's target_distro
                dist_suffix = ""
                if new_build.target_distro:
                     dist = db_session.query(Distribution).filter(Distribution.id == new_build.target_distro).first()
                     if dist and dist.dist_suffix:
                         dist_suffix = dist.dist_suffix
                         log_msg(f"Using distribution suffix: {dist_suffix}")

                # 4. Generate Spec
                log_msg("Generating SPEC file...")

                # Build changelog history from previous successful builds for same distro
                changelog_history = []
                seen_build_numbers = set()
                prev_builds = db_session.query(Build).filter(
                    Build.project_id == project_id,
                    Build.id != new_build.id,
                    Build.status == "success",
                    Build.build_evr.isnot(None),
                    Build.target_distro == new_build.target_distro
                ).order_by(Build.build_number.desc()).all()
                for pb in prev_builds:
                    if pb.build_number in seen_build_numbers:
                        continue
                    seen_build_numbers.add(pb.build_number)
                    try:
                        dt = time.strptime(pb.started_at, "%Y-%m-%d %H:%M:%S")
                        date_str = time.strftime("%a %b %d %Y", dt)
                    except (ValueError, TypeError):
                        date_str = time.strftime("%a %b %d %Y")
                    changelog_history.append({
                        "date": date_str,
                        "evr": pb.build_evr,
                        "message": pb.changelog_message,
                    })

                spec_path, build_evr = self._generate_spec_file(
                    project, project.build_config, build_dir,
                    name_suffix, dist_suffix, remote_val, ts_val,
                    changelog_message=new_build.changelog_message or "",
                    changelog_history=changelog_history,
                )
                new_build.build_evr = build_evr
                db_session.commit()
                log_msg(f"SPEC file created at {spec_path}")
                
                # 5. Run rpmbuild via Podman
                # We mount the build directory to /root/rpmbuild in the container
                # The container needs rpm-build installed.
                
                container_image = new_build.target_distro if new_build.target_distro else "almalinux:9"
                container_build_dir = "/root/rpmbuild"
                
                # Install dependencies script
                # 1. rpm-build
                # 2. user specified build_requires
                deps = ["rpm-build", "systemd-rpm-macros"]
                # epel-release is useful for RHEL-based distros but doesn't exist on Fedora
                if not container_image.startswith("fedora"):
                    deps.append("epel-release")
                if project.build_config.build_requires:
                    deps.extend(project.build_config.build_requires)
                
                # Use persistent storage for podman images so they are cached between restarts
                # usually /data/podman-storage in the container
                storage_root = os.path.join(os.path.dirname(BUILD_ROOT), "podman-storage")
                os.makedirs(storage_root, exist_ok=True)

                # Use a fixed runroot in /tmp to avoid stale boot ID errors after reboots.
                # /tmp is tmpfs and gets cleared on reboot, so no stale boot ID state.
                # Must be fixed (not per-build) to match what the shared --root storage DB expects.
                run_root = "/tmp/podman-run-rpmworks"
                os.makedirs(run_root, exist_ok=True)

                # Auto-recover from stale boot-ID state left after a host reboot.
                # The runroot lives in /tmp (tmpfs) so it disappears on reboot, but
                # /run/libpod may linger. Podman detects the mismatch and refuses to
                # run — we clear both dirs and let podman reinitialise cleanly.
                _probe = subprocess.run(
                    ["podman", "--root", storage_root, "--runroot", run_root, "info"],
                    capture_output=True, text=True
                )
                if "boot ID" in _probe.stderr:
                    log_msg("Podman: stale boot-ID detected after reboot — clearing state and continuing.")
                    import shutil
                    for _p in [run_root, "/run/libpod"]:
                        shutil.rmtree(_p, ignore_errors=True)
                    os.makedirs(run_root, exist_ok=True)

                # Cached builder image with deps preinstalled, keyed by a hash of the deps list
                # so a new image is built automatically whenever build_requires changes.
                deps_hash = hashlib.md5(" ".join(sorted(deps)).encode()).hexdigest()[:8]
                safe_image_name = container_image.replace(':', '-').replace('/', '-')
                cache_image = f"rpmworks-builder-{safe_image_name}-{deps_hash}"

                # File lock prevents concurrent builds from racing to create the same cache image
                lock_path = os.path.join(run_root, f"cache-{deps_hash}.lock")
                lock_fd = open(lock_path, "w")
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_EX)
                    check = subprocess.run(
                        ["podman", "--root", storage_root, "--runroot", run_root,
                         "image", "exists", cache_image],
                        capture_output=True
                    )
                    if check.returncode != 0:
                        log_msg(f"Skapar cachad byggmiljö: {cache_image} (görs bara en gång per deps-kombination)")
                        tmp_name = f"rpmworks-tmp-{int(time.time())}"
                        install_cmd = f"dnf install -y {' '.join(deps)} && dnf clean all"
                        _cache_proc = subprocess.Popen(
                            ["podman", "--root", storage_root, "--runroot", run_root,
                             "run", "--name", tmp_name, "--network=host",
                             container_image, "/bin/bash", "-c", install_cmd],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
                        )
                        _cache_out = _cache_err = ""
                        while True:
                            try:
                                _cache_out, _cache_err = _cache_proc.communicate(timeout=5)
                                break
                            except subprocess.TimeoutExpired:
                                try:
                                    check_cancel("cache image setup")
                                except BuildCancelled:
                                    _cache_proc.kill()
                                    _cache_proc.communicate()
                                    subprocess.run(
                                        ["podman", "--root", storage_root, "--runroot", run_root, "rm", "-f", tmp_name],
                                        capture_output=True
                                    )
                                    raise
                        r_returncode = _cache_proc.returncode
                        if r_returncode != 0:
                            log_msg(f"VARNING: kunde inte skapa cache-image, faller tillbaka på bas-image\n{_cache_err}")
                            subprocess.run(
                                ["podman", "--root", storage_root, "--runroot", run_root, "rm", tmp_name],
                                capture_output=True
                            )
                            cache_image = container_image
                        else:
                            subprocess.run(
                                ["podman", "--root", storage_root, "--runroot", run_root,
                                 "commit", tmp_name, cache_image],
                                check=True, capture_output=True
                            )
                            subprocess.run(
                                ["podman", "--root", storage_root, "--runroot", run_root, "rm", tmp_name],
                                capture_output=True
                            )
                            log_msg(f"Cachad byggmiljö skapad: {cache_image}")
                    else:
                        log_msg(f"Återanvänder cachad byggmiljö: {cache_image}")
                finally:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                    lock_fd.close()

                # RPMBuild command
                # We need to point to the spec file INSIDE the container
                spec_filename = os.path.basename(spec_path)
                container_spec_path = f"{container_build_dir}/SPECS/{spec_filename}"

                build_cmd = f"rpmbuild -bb {container_spec_path}"
                full_container_cmd = build_cmd

                podman_cmd = [
                    "podman",
                    "--root", storage_root,
                    "--runroot", run_root,
                    "run", "--rm",
                    "--network=host",
                    "-v", f"{build_dir}:{container_build_dir}:Z",
                    cache_image,
                    "/bin/bash", "-c", full_container_cmd
                ]

                log_msg(f"Launching Podman container: {cache_image}")
                log_msg(f"Command: {full_container_cmd}")
                
                process = subprocess.Popen(
                    podman_cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True
                )

                stdout = stderr = ""
                while True:
                    try:
                        stdout, stderr = process.communicate(timeout=5)
                        break
                    except subprocess.TimeoutExpired:
                        try:
                            check_cancel("RPM build")
                        except BuildCancelled:
                            process.kill()
                            process.communicate()
                            raise

                if stdout: log_msg(stdout)
                if stderr: log_msg(stderr)
                
                if process.returncode == 0:
                    log_msg("Build SUCCESS!")
                    new_build.status = "success"
                    project.status = "success"
                    
                    rpms_dir = os.path.join(build_dir, 'RPMS')
                    rpm_files = []
                    for root, dirs, files in os.walk(rpms_dir):
                        for file in files:
                            if file.endswith(".rpm"):
                                rpm_files.append(os.path.join(root, file))
                    
                    new_build.rpm_files = rpm_files
                    log_msg(f"Generated packages: {', '.join([os.path.basename(f) for f in rpm_files])}")

                    # Track the EVR actually built, not the pre-build estimate from the spec/UI fields
                    expected_name = (project.build_config.rpm_name or project.name) + name_suffix
                    actual_evr = evr_from_rpm_files(rpm_files, expected_name)
                    if actual_evr:
                        if actual_evr != build_evr:
                            log_msg(f"Build EVR from RPM header: {actual_evr} (spec estimate was {build_evr})")
                        build_evr = actual_evr
                        new_build.build_evr = actual_evr
                    else:
                        log_msg("WARNING: could not determine EVR from built RPMs — clearing build_evr")
                        new_build.build_evr = None
                    db_session.commit()

                    # 6. Run post-build script (non-fatal — a script failure must not fail the build)
                    if project.source_config.post_build_script:
                        log_msg("Running post-build script...")
                        ssh_post = SSHService()
                        connected_post, msg_post = ssh_post.connect(
                            project.source_config.host,
                            project.source_config.username,
                            None,
                            project.source_config.ssh_key_path,
                        )
                        if not connected_post:
                            log_msg(f"WARNING: Could not connect for post-build script: {msg_post}")
                            new_build.status = "warning"
                            project.status = "warning"
                        else:
                            rpm_files_str = " ".join([os.path.basename(f) for f in rpm_files])
                            _post_build_env = project.source_config.build_env or {}
                            _build_env_exports = "".join(
                                f"export {k}={shlex.quote(str(v))}\n"
                                for k, v in _post_build_env.items()
                            )
                            # build_env first, then RPMWORKS_* so they cannot be overridden
                            env_prefix = (
                                _build_env_exports +
                                f"export RPMWORKS_BUILD_NUMBER='{new_build.build_number}'\n"
                                f"export RPMWORKS_BUILD_EVR='{build_evr}'\n"
                                f"export RPMWORKS_PROJECT_NAME='{project.name}'\n"
                                f"export RPMWORKS_RPM_FILES='{rpm_files_str}'\n"
                            )
                            full_script = env_prefix + "\n" + project.source_config.post_build_script
                            code_post, out_post, err_post = ssh_post.execute_command(
                                full_script, cwd=project.source_config.path
                            )
                            if out_post:
                                log_msg(f"Post-build output:\n{out_post}")
                            if err_post:
                                log_msg(f"Post-build stderr:\n{err_post}")
                            if code_post != 0:
                                log_msg(f"WARNING: Post-build script failed (exit code {code_post}) — RPM is built but post-build step did not complete")
                                new_build.status = "warning"
                                project.status = "warning"
                            else:
                                log_msg("Post-build script completed successfully.")
                            ssh_post.close()

                else:
                    log_msg("Build FAILED.")
                    new_build.status = "failed"
                    project.status = "failed"
                    
            except BuildCancelled as e:
                log_msg(f"BUILD CANCELLED: {str(e)}")
                new_build.status = "cancelled"
                project.status = "failed"

            except Exception as e:
                log_msg(f"CRITICAL ERROR: {str(e)}")
                new_build.status = "failed"
                project.status = "failed"

            finally:
                new_build.completed_at = time.strftime("%Y-%m-%d %H:%M:%S")
                new_build.build_log = "\n".join(log)
                db_session.commit()
                
        except Exception as outer_e:
            print(f"Database error in build task: {outer_e}")
        finally:
            db_session.close()
