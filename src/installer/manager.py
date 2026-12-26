import fcntl
import json
import os
from pathlib import Path
import plistlib
import re
import subprocess
import sys
import time

if __name__ == '__main__':
    sys.dont_write_bytecode = True
import mi_state

MODE, SOURCE = sys.argv[1], Path(sys.argv[2])
ROOT = Path.home() / 'Library/MacIsland'
AGENT = Path.home() / 'Library/LaunchAgents/com.macisland.loader.plist'
STATE = ROOT / 'installation.plist'
LEGACY_STATE = ROOT / 'notch-backup/state.plist'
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
LOADER_MODULES = ('mi_processes.py', 'mi_state.py', 'mi_watch.py', 'mi_diagnostics.py')
FILES.update({name: ROOT / name for name in LOADER_MODULES})
FILES[ALLOW_UNVERIFIED_FILE.name] = ALLOW_UNVERIFIED_FILE
AUXILIARY = [ROOT / name for name in ('loader.lock', 'loader.log', 'loader-error.log',
                                      'loader-state.json', 'loader-state.json.next')]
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


def replace_file(source, destination, mode):
    if source.is_symlink():  # Original file from a v1 uninstall.
        destination.parent.mkdir(parents=True, exist_ok=True)
        staged = destination.with_name(destination.name + '.notch-next')
        staged.symlink_to(os.readlink(source))
        try:
            staged.replace(destination)
        finally:
            staged.unlink(missing_ok=True)
    else:
        mi_state.write_entry(destination, source.read_bytes(), mode)


def installation_state():
    """v1 systems may have pre-existing user files. Never discard those on migration."""
    for path in (STATE, LEGACY_STATE):
        if path.is_symlink():
            raise RuntimeError(f'Unexpected installation symlink: {path}')
        if path.is_file():
            state = plistlib.loads(path.read_bytes())
            if state.get('version') not in (1, 2) or not set(state['files']).issubset(FILES):
                raise RuntimeError(f'Unrecognized installation metadata: {path}')
            return state
    return None


def installation_receipt(previous, preferences):
    managed = set(previous['files']) if previous else set()
    if previous and previous['version'] == 1:
        if any(item['existed'] for item in previous['files'].values()):
            raise RuntimeError('A legacy installation holds original user files. Uninstall it first to restore them.')
        if not previous['auxiliary_existed'].get(ALLOW_UNVERIFIED_FILE.name):
            managed.add(ALLOW_UNVERIFIED_FILE.name)
    for name, path in FILES.items():
        if path.is_symlink() or (path.exists() and (name not in managed or not path.is_file())):
            raise RuntimeError(f'Refusing to replace unmanaged entry: {path}')
    original = list(previous['preferences']) if previous else []
    saved_keys = {(v['domain'], v['key']) for v in original}
    for domain, key, value in preferences:
        if (domain, key) not in saved_keys:
            original.append({'domain': domain, 'key': key, **value})
    digests = []
    if not path_entry_exists(CALL_CONTAINER_COPY):
        digests.append(mi_state.file_digest(SOURCE / CALL.name))
    elif previous and mi_state.owns_call_copy(CALL_CONTAINER_COPY, previous):
        digests = list(dict.fromkeys((mi_state.file_digest(CALL_CONTAINER_COPY),
                                      mi_state.file_digest(SOURCE / CALL.name))))
    return {
        'version': 2, 'call_copy_digests': digests,
        'files': list(FILES),
        'preferences': original,
        'auxiliary_existed': (previous['auxiliary_existed'] if previous else
                              {p.name: p.exists() for p in AUXILIARY}),
        'container_dir_existed': (previous or {}).get('container_dir_existed', CALL_CONTAINER_COPY.parent.exists()),
    }


def retire_legacy_state():
    LEGACY_STATE.unlink(missing_ok=True)
    try:
        LEGACY_STATE.parent.rmdir()
    except OSError:
        pass  # Never remove unrelated files.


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


def restore_original(state):
    legacy = state['version'] == 1
    originals = {name: item for name, item in state['files'].items() if item['existed']} if legacy else {}
    for name in originals:
        if not path_entry_exists(LEGACY_STATE.parent / name):
            raise RuntimeError(f'Missing original file: {name}')
    run('/bin/launchctl', 'bootout', DOMAIN, str(AGENT), required=False)
    stopped_spotlight = _stop_installed_providers(required=False, check_state=state)
    for saved in state['preferences']:
        write_preference(saved['domain'], saved['key'], saved)
    for name in state['files']:
        if name in originals:
            replace_file(LEGACY_STATE.parent / name, FILES[name], originals[name]['mode'])
        else:
            FILES[name].unlink(missing_ok=True)
    if 'agent.plist' in originals:
        run('/bin/launchctl', 'bootstrap', DOMAIN, str(AGENT))
    else:
        run('/bin/launchctl', 'kickstart', '-k', MENU_SERVICE)
    if stopped_spotlight:
        reload_running_spotlight(stopped=True, ensure=False)
    for path in AUXILIARY:
        if not state['auxiliary_existed'].get(path.name, False):
            path.unlink(missing_ok=True)
    if legacy and not state['auxiliary_existed'].get(ALLOW_UNVERIFIED_FILE.name):
        ALLOW_UNVERIFIED_FILE.unlink(missing_ok=True)
    if mi_state.owns_call_copy(CALL_CONTAINER_COPY, state):
        CALL_CONTAINER_COPY.unlink()
        if not state.get('container_dir_existed', True):
            try:
                CALL_CONTAINER_COPY.parent.rmdir()
            except OSError:
                pass
    for name in originals:
        (LEGACY_STATE.parent / name).unlink()
    if legacy:
        retire_legacy_state()
    STATE.unlink(missing_ok=True)


def rollback(entries, values, stopped_spotlight):
    """Restore only the current transaction. File contents never go into the receipt."""
    run('/bin/launchctl', 'bootout', DOMAIN, str(AGENT), required=False)
    stopped_spotlight = _stop_installed_providers(required=False) or stopped_spotlight
    for path, entry in entries.items():
        if entry is None:
            path.unlink(missing_ok=True)
        else:
            mi_state.write_entry(path, *entry)
    for domain, key, saved in values:
        write_preference(domain, key, saved)
    (ROOT / 'loader-state.json').unlink(missing_ok=True)
    (ROOT / 'loader-state.json.next').unlink(missing_ok=True)
    if entries[ROOT / 'island.dylib'] and entries[ROOT / 'loader.py']:
        subprocess.run(['/usr/bin/python3', str(ROOT / 'loader.py')], check=False)
    if entries[AGENT]:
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
    previous = installation_state()
    preferences = active_preferences()
    values = [(d, k, preference(d, k)) for d, k, _ in preferences]
    state = installation_receipt(previous, values)
    # Rollback lives only in process memory until the new agent starts.
    targets = [*FILES.values(), STATE]
    if state["call_copy_digests"]:
        targets.append(CALL_CONTAINER_COPY)
    entries = {path: (path.read_bytes(), path.stat().st_mode & 0o777) if path.is_file() else None
               for path in targets}
    stopped_spotlight = False
    try:
        # Stop the previous periodic check before replacing what it loads.
        run('/bin/launchctl', 'bootout', DOMAIN, str(AGENT), required=False)
        stopped_spotlight = _stop_installed_providers(required=False, check_state=state)
        replace_file(SOURCE / 'island.dylib', ROOT / 'island.dylib', 0o755)
        for name in (*LOADER_MODULES, 'loader.py'):
            replace_file(SOURCE / name, FILES[name], 0o644)
        replace_file(SOURCE / MUSIC.name, MUSIC, 0o755)
        replace_file(SOURCE / CALL.name, CALL, 0o755)
        if allow_unverified_build():
            mi_state.write_entry(ALLOW_UNVERIFIED_FILE, b'1\n', 0o600)
        else:
            ALLOW_UNVERIFIED_FILE.unlink(missing_ok=True)
        for domain, key, value in preferences:
            write_preference(domain, key, {'present': True, 'value': value})
        mi_state.write_entry(STATE, plistlib.dumps(state), 0o600)
        # Apply synchronously first; the island must load. Provider layouts
        # are optional and only reported if they cannot be applied.
        subprocess.run(['/usr/bin/python3', str(ROOT / 'loader.py')], check=True)
        mi_state.write_entry(AGENT, plistlib.dumps(agent_definition()), 0o644)
        # Its first run finds the instances just patched and leaves them alone.
        run('/bin/launchctl', 'bootstrap', DOMAIN, str(AGENT))
    except BaseException:
        print('Installation failed; rolling back this operation.', file=sys.stderr)
        rollback(entries, values, stopped_spotlight)
        raise
    if previous and previous['version'] == 1:
        retire_legacy_state()
    reload_running_spotlight(stopped=stopped_spotlight)
    print('Installed MacIsland Notch. Login injection and automatic reapplication are enabled.')


def main():
    ROOT.mkdir(parents=True, exist_ok=True)
    lock_path = ROOT / 'installer.lock'
    # Keep this inode stable, including after removal, for concurrent waiters.
    with lock_path.open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if MODE == '--uninstall':
            state = installation_state()
            if state is None:
                raise RuntimeError('No managed MacIsland Notch installation found')
            restore_original(state)
            print('Removed MacIsland Notch and restored the original preferences.')
        else:
            install()


if __name__ == '__main__':
    main()
