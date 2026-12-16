import fcntl
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import subprocess
import sys
import time

MODE, SOURCE = sys.argv[1], Path(sys.argv[2])
ROOT = Path.home() / 'Library/MacIsland'
AGENT = Path.home() / 'Library/LaunchAgents/com.macisland.loader.plist'
BACKUP = ROOT / 'notch-backup'
STATE = BACKUP / 'state.plist'
DOMAIN = f'gui/{os.getuid()}'
MENU_SERVICE = f'{DOMAIN}/com.apple.MenuBarAgent'
ALLOW_UNVERIFIED_ENV = 'MACISLAND_ALLOW_UNVERIFIED_BUILD'
ALLOW_UNVERIFIED_FILE = ROOT / 'allow-unverified'
MENUBAR_GROUP_CONTAINER = Path.home() / 'Library/Group Containers/com.apple.MenuBar'
MENUBAR_GROUP_DOMAIN = str(MENUBAR_GROUP_CONTAINER / 'Library/Preferences/com.apple.MenuBar')
PREFERENCES = [
    (MENUBAR_GROUP_DOMAIN, 'ShowSoftwareNotch', False),
    (MENUBAR_GROUP_DOMAIN, 'EmulateCenterHUD', True),
    ('com.apple.campo', 'SupportsIslandMitosis', True),
]
FILES = {'island.dylib': ROOT / 'island.dylib', 'loader.py': ROOT / 'loader.py', 'agent.plist': AGENT}
MUSIC = ROOT / 'notch-music.dylib'
CALL = ROOT / 'notch-call.dylib'
CALL_CONTAINER_COPY = (
    Path.home() / 'Library/Containers/com.apple.InCallService/Data/Library/MacIsland/notch-call.dylib'
)
FILES[MUSIC.name] = MUSIC
FILES[CALL.name] = CALL
PROVIDER_LIBS = (MUSIC, CALL)
AUXILIARY = [ROOT / name for name in ('loader.lock', 'loader.log', 'loader-error.log',
                                      'loader-state.json', 'loader-state.json.next',
                                      ALLOW_UNVERIFIED_FILE.name)]
WATCHER_THROTTLE_INTERVAL = 10


def allow_unverified_build(env=None):
    source = os.environ if env is None else env
    return source.get(ALLOW_UNVERIFIED_ENV, '').strip().lower() in ('1', 'true', 'yes')


def sip_filesystem_protected():
    result = run('/usr/bin/csrutil', 'status', required=False)
    if result.returncode != 0:
        return False
    text = result.stdout.decode('utf-8', 'replace')
    if re.search(r'status:\s*disabled', text, re.IGNORECASE):
        return False
    if re.search(r'Filesystem Protections:\s*disabled', text, re.IGNORECASE):
        return False
    return bool(
        re.search(r'Filesystem Protections:\s*enabled', text, re.IGNORECASE)
        or re.search(r'status:\s*enabled', text, re.IGNORECASE)
    )


def group_container_accessible():
    try:
        if not MENUBAR_GROUP_CONTAINER.exists():
            return True
        return os.access(MENUBAR_GROUP_CONTAINER, os.R_OK | os.W_OK | os.X_OK)
    except OSError:
        return False


def active_preferences():
    if not sip_filesystem_protected() or group_container_accessible():
        return PREFERENCES
    return [
        ('com.apple.MenuBarAgent' if domain == PREFERENCES[0][0] else domain, key, value)
        for domain, key, value in PREFERENCES
    ]


def run(*args, required=True):
    try:
        return subprocess.run(args, check=required, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except subprocess.CalledProcessError as error:
        details = (error.stderr or error.stdout or b'').decode('utf-8', 'replace').strip()
        if details:
            print(details, file=sys.stderr)
        raise


def preference(domain, key):
    saved = json.loads(run('/usr/bin/osascript', '-l', 'JavaScript', str(SOURCE / 'preferences.js'), domain, key).stdout)
    if saved['present'] and type(saved['value']) not in (bool, int, str):
        raise RuntimeError(f'Unsupported existing preference type: {key}; no settings changed')
    return saved


def write_preference(domain, key, saved):
    run('/usr/bin/osascript', '-l', 'JavaScript', str(SOURCE / 'preferences.js'), domain, key, json.dumps(saved))


def path_entry_exists(path):
    return path.is_symlink() or path.is_file()


def copy_entry(source, destination):
    destination.unlink(missing_ok=True)
    if source.is_symlink():
        destination.symlink_to(os.readlink(source))
    else:
        shutil.copy2(source, destination)


def replace_file(source, destination, mode):
    destination.parent.mkdir(parents=True, exist_ok=True)
    staged = destination.with_name(destination.name + '.notch-next')
    staged.unlink(missing_ok=True)
    try:
        if source.is_symlink():
            staged.symlink_to(os.readlink(source))
        else:
            shutil.copyfile(source, staged)
            staged.chmod(mode)
        staged.replace(destination)
    finally:
        staged.unlink(missing_ok=True)


def save_original():
    if STATE.is_file():
        state = plistlib.loads(STATE.read_bytes())
        changed = False
        for extra in PROVIDER_LIBS:
            if extra.name not in state['files']:
                if path_entry_exists(extra):
                    raise RuntimeError(f'Unmanaged provider library exists: {extra}')
                state['files'][extra.name] = {'existed': False, 'mode': 0o755}
                changed = True
        if changed:
            temporary = BACKUP / 'state.next'
            temporary.write_bytes(plistlib.dumps(state))
            temporary.chmod(0o600)
            temporary.replace(STATE)
        return state
    for extra in PROVIDER_LIBS:
        if path_entry_exists(extra):
            raise RuntimeError(f'Unmanaged provider library exists: {extra}')
    if BACKUP.exists():
        raise RuntimeError(f'Incomplete backup exists: {BACKUP}; refusing to overwrite it')
    state = {'version': 1, 'files': {}, 'preferences': [],
             'auxiliary_existed': {p.name: p.exists() for p in AUXILIARY}}
    # Read every setting before creating or modifying installation state.
    for domain, key, _ in active_preferences():
        state['preferences'].append({'domain': domain, 'key': key, **preference(domain, key)})
    BACKUP.mkdir(parents=True, mode=0o700)
    try:
        for name, path in FILES.items():
            exists = path_entry_exists(path)
            mode = 0o644 if not exists or path.is_symlink() else (path.stat().st_mode & 0o777)
            state['files'][name] = {'existed': exists, 'mode': mode}
            if exists:
                copy_entry(path, BACKUP / name)
        temporary = BACKUP / 'state.next'
        temporary.write_bytes(plistlib.dumps(state))
        temporary.chmod(0o600)
        temporary.replace(STATE)
    except BaseException:
        # Only files created by this attempt, before any live state was changed.
        for name in [*FILES, 'state.next', 'state.plist']:
            (BACKUP / name).unlink(missing_ok=True)
        BACKUP.rmdir()
        raise
    return state


def preferred_loader_script():
    staged = SOURCE / 'loader.py'
    return staged if staged.is_file() else (ROOT / 'loader.py')


def _stop_installed_providers(*, required=True, check_state=None):
    if check_state is not None and not any(lib.name in check_state['files'] for lib in PROVIDER_LIBS):
        return False
    if not any(lib.is_file() for lib in PROVIDER_LIBS):
        return False
    script = preferred_loader_script()
    if not script.is_file():
        return False
    result = run('/usr/bin/python3', str(script), '--stop-providers', '--json', required=required)
    if result.returncode != 0:
        return False
    stdout = result.stdout.decode('utf-8', 'replace').strip()
    if stdout.startswith('{'):
        try:
            payload = json.loads(stdout)
            stopped = payload.get('stopped', [])
            if isinstance(stopped, list):
                return 'spotlight' in stopped
        except ValueError:
            pass
    return b'Stopped patched Spotlight' in result.stdout.splitlines()


def _restore_files_and_preferences(file_entries, backup_dir, preferences):
    for name, details in file_entries.items():
        path = FILES[name]
        if details['existed']:
            replace_file(backup_dir / name, path, details['mode'])
        else:
            path.unlink(missing_ok=True)
    for domain, key, saved in preferences:
        write_preference(domain, key, saved)


def restore_original(state, stopped_spotlight=False):
    for name, details in state['files'].items():
        if details['existed'] and not path_entry_exists(BACKUP / name):
            raise RuntimeError(f'Missing backup: {BACKUP / name}; restoration stopped')
    # Stop the periodic check first, so it cannot reapply what is being removed.
    run('/bin/launchctl', 'bootout', DOMAIN, str(AGENT), required=False)
    stopped_spotlight = _stop_installed_providers(required=False, check_state=state) or stopped_spotlight
    preferences = [(saved['domain'], saved['key'], saved) for saved in state['preferences']]
    _restore_files_and_preferences(state['files'], BACKUP, preferences)
    if state['files']['agent.plist']['existed']:
        run('/bin/launchctl', 'bootstrap', DOMAIN, str(AGENT))
    else:
        run('/bin/launchctl', 'kickstart', '-k', MENU_SERVICE)
    if stopped_spotlight:
        reload_running_spotlight(stopped=True, ensure=False)
    for name in FILES:
        (BACKUP / name).unlink(missing_ok=True)
    STATE.unlink()
    BACKUP.rmdir()
    for path in AUXILIARY:
        # States written by earlier versions do not list newer auxiliary files.
        if not state['auxiliary_existed'].get(path.name, False):
            path.unlink(missing_ok=True)
    if CALL_CONTAINER_COPY.is_file() or CALL_CONTAINER_COPY.is_symlink():
        CALL_CONTAINER_COPY.unlink(missing_ok=True)
        try:
            CALL_CONTAINER_COPY.parent.rmdir()
        except OSError:
            pass


def sync_allow_unverified_file(enabled=None):
    active = allow_unverified_build() if enabled is None else bool(enabled)
    if active:
        staged = ALLOW_UNVERIFIED_FILE.with_name(ALLOW_UNVERIFIED_FILE.name + '.notch-next')
        staged.unlink(missing_ok=True)
        try:
            staged.write_text('1\n', encoding='utf-8')
            staged.chmod(0o600)
            staged.replace(ALLOW_UNVERIFIED_FILE)
        finally:
            staged.unlink(missing_ok=True)
    else:
        ALLOW_UNVERIFIED_FILE.unlink(missing_ok=True)


def snapshot_current():
    """Copy the currently installed files, so a failed upgrade can return to them."""
    folder = SOURCE / 'previous'
    folder.mkdir()
    snapshot = {}
    for name, path in FILES.items():
        exists = path_entry_exists(path)
        mode = 0o644 if not exists or path.is_symlink() else (path.stat().st_mode & 0o777)
        snapshot[name] = {'existed': exists, 'mode': mode}
        if exists:
            copy_entry(path, folder / name)
    preferences = [
        (domain, key, preference(domain, key)) for domain, key, _ in active_preferences()
    ]
    allow_unverified_existed = path_entry_exists(ALLOW_UNVERIFIED_FILE)
    return snapshot, preferences, allow_unverified_existed


def restore_previous(previous, stopped_spotlight=False):
    """Return to the installation that was working before this upgrade."""
    snapshot, preferences, allow_unverified_existed = previous
    folder = SOURCE / 'previous'
    run('/bin/launchctl', 'bootout', DOMAIN, str(AGENT), required=False)
    stopped_spotlight = _stop_installed_providers(required=False) or stopped_spotlight
    _restore_files_and_preferences(snapshot, folder, preferences)
    sync_allow_unverified_file(allow_unverified_existed)
    # Clear state recorded by the failed upgrade and synchronously restore the
    # previous loader before enabling its periodic LaunchAgent.
    (ROOT / 'loader-state.json').unlink(missing_ok=True)
    (ROOT / 'loader-state.json.next').unlink(missing_ok=True)
    if snapshot['island.dylib']['existed'] and snapshot['loader.py']['existed']:
        subprocess.run(['/usr/bin/python3', str(ROOT / 'loader.py')], check=False)
    if snapshot['agent.plist']['existed']:
        run('/bin/launchctl', 'bootstrap', DOMAIN, str(AGENT), required=False)
    else:
        run('/bin/launchctl', 'kickstart', '-k', MENU_SERVICE, required=False)
    if stopped_spotlight:
        reload_running_spotlight(stopped=True, ensure=False)


def agent_definition():
    definition = {
        'Label': 'com.macisland.loader',
        'ProgramArguments': ['/usr/bin/python3', str(ROOT / 'loader.py'), '--watch'],
        'RunAtLoad': True,
        'KeepAlive': True,
        'ThrottleInterval': WATCHER_THROTTLE_INTERVAL,
        'ProcessType': 'Background',
        'StandardOutPath': str(ROOT / 'loader.log'),
        'StandardErrorPath': str(ROOT / 'loader-error.log'),
    }
    if allow_unverified_build():
        definition['EnvironmentVariables'] = {ALLOW_UNVERIFIED_ENV: '1'}
    return definition


def reload_running_spotlight(*, stopped=False, ensure=True):
    """Refresh the native cutout client after MenuBarAgent is ready."""
    service = f'{DOMAIN}/com.apple.campo'
    try:
        if not stopped:
            state = run('/bin/launchctl', 'print', service, required=False)
            if state.returncode or not re.search(rb'^\s*pid = [1-9]\d*\s*$', state.stdout, re.MULTILINE):
                return
        run('/bin/launchctl', 'kickstart', '-k', service)
        if ensure:
            for _ in range(20):
                restarted = run('/bin/launchctl', 'print', service, required=False)
                if restarted.returncode == 0 and re.search(
                    rb'^\s*pid = [1-9]\d*\s*$', restarted.stdout, re.MULTILINE
                ):
                    break
                time.sleep(0.15)
            run('/usr/bin/python3', str(ROOT / 'loader.py'), '--ensure', '--wait')
    except (OSError, subprocess.CalledProcessError) as error:
        # The island is installed even if this optional consumer cannot reload.
        print(f'Could not reload Spotlight: {error}. If it stays detached, run: '
              f'launchctl kickstart -k {service}', file=sys.stderr)


def install():
    upgrading = STATE.is_file()
    state = save_original()
    previous = snapshot_current() if upgrading else None
    stopped_spotlight = False
    try:
        # Stop the previous periodic check before replacing what it loads.
        run('/bin/launchctl', 'bootout', DOMAIN, str(AGENT), required=False)
        stopped_spotlight = _stop_installed_providers(required=False, check_state=state)
        replace_file(SOURCE / 'island.dylib', ROOT / 'island.dylib', 0o755)
        replace_file(SOURCE / 'loader.py', ROOT / 'loader.py', 0o644)
        replace_file(SOURCE / MUSIC.name, MUSIC, 0o755)
        replace_file(SOURCE / CALL.name, CALL, 0o755)
        sync_allow_unverified_file()
        for domain, key, value in active_preferences():
            write_preference(domain, key, {'present': True, 'value': value})
        # Apply synchronously first; the island must load. Provider layouts
        # are optional and only reported if they cannot be applied.
        subprocess.run(['/usr/bin/python3', str(ROOT / 'loader.py')], check=True)
        (SOURCE / 'agent.plist').write_bytes(plistlib.dumps(agent_definition()))
        replace_file(SOURCE / 'agent.plist', AGENT, 0o644)
        # Its first run finds the instances just patched and leaves them alone.
        run('/bin/launchctl', 'bootstrap', DOMAIN, str(AGENT))
    except BaseException:
        if previous is not None:
            print('Upgrade failed; restoring the previously installed version.', file=sys.stderr)
            restore_previous(previous, stopped_spotlight)
        else:
            print('Installation failed; restoring the saved pre-install state.', file=sys.stderr)
            restore_original(state, stopped_spotlight)
        raise
    reload_running_spotlight(stopped=stopped_spotlight)
    print('Installed MacIsland Notch. Login injection and automatic reapplication are enabled.')
    print(f'Original files and preferences: {BACKUP}')


def main():
    ROOT.mkdir(parents=True, exist_ok=True)
    lock_path = ROOT / 'installer.lock'
    # Keep this inode stable, including after removal, for concurrent waiters.
    with lock_path.open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if MODE == '--uninstall':
            if not STATE.is_file():
                raise RuntimeError('No MacIsland Notch backup found; existing MacIsland files were left untouched')
            restore_original(plistlib.loads(STATE.read_bytes()))
            print('Removed MacIsland Notch; restored the saved pre-install files and preferences.')
        else:
            install()


if __name__ == '__main__':
    main()
