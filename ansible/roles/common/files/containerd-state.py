"""Read-only validation of the config loaded by the process serving the CRI."""

from pathlib import Path
import os
import re
import stat
import subprocess
import sys


CONFIG = Path('/etc/containerd/config.toml')
SOCKET = '/run/containerd/containerd.sock'
PROC = Path('/proc')


def unit_property(name):
    _, value = subprocess.check_output([
        'busctl', '--timeout=8s', 'get-property', 'org.freedesktop.systemd1',
        '/org/freedesktop/systemd1/unit/containerd_2eservice',
        'org.freedesktop.systemd1.Service', name,
    ], text=True).split()
    return int(value)


def file_identity(st):
    return st.st_dev, st.st_ino, st.st_ctime_ns, st.st_mtime_ns


def verify(expected):
    subprocess.run(['systemctl', 'is-active', '--quiet', 'containerd'], check=True, timeout=8)
    pid = unit_property('MainPID')
    started = unit_property('ExecMainStartTimestamp') * 1000  # systemd returns microseconds.
    if not pid or not started:
        raise ValueError('service containerd sans processus démarré')
    proc = PROC / str(pid)
    args = (proc / 'cmdline').read_bytes().rstrip(b'\0').split(b'\0')
    config_arg = os.fsencode(CONFIG)
    if (proc / 'exe').resolve(strict=True).name != 'containerd' or args[1:] not in (
        [], [b'--config', config_arg], [b'-c', config_arg], [b'--config=' + config_arg],
    ):
        raise ValueError('commande containerd inattendue ; configuration chargée non prouvée')
    if not re.search(r'\sv?2\.\d', subprocess.check_output([proc / 'exe', '--version'], text=True, timeout=8)):
        raise ValueError('la version du processus containerd actif doit être 2.x')
    # containerd 2.x does not expose pinned_images through CRI Status; require the exact
    # import-free template to have been loaded at startup, not just parsed on disk.
    fd = os.open(CONFIG, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as config:
        st = os.fstat(config.fileno())
        if (not stat.S_ISREG(st.st_mode) or st.st_uid != 0 or st.st_mode & 0o022 or
                max(st.st_mtime_ns, st.st_ctime_ns) >= started or
                config.read(len(expected) + 1) != expected or
                file_identity(CONFIG.lstat()) != file_identity(st)):
            raise ValueError('configuration containerd modifiée, divergente ou non chargée par le service')
    sockets = set()
    for line in (proc / 'net/unix').read_text().splitlines()[1:]:
        fields = line.split(maxsplit=7)
        if len(fields) == 8 and fields[3] == '00010000' and fields[7] == SOCKET:
            sockets.add(f'socket:[{fields[6]}]')
    fds = set()
    for fd in (proc / 'fd').iterdir():
        try:
            fds.add(os.readlink(fd))
        except FileNotFoundError:  # Transient client descriptors can close during enumeration.
            pass
    if len(sockets) != 1 or not sockets <= fds or unit_property('MainPID') != pid:
        raise ValueError('le processus containerd ne possède pas le socket CRI attendu ou a changé')


if __name__ == '__main__':
    try:
        verify(sys.stdin.buffer.read())
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        sys.exit(f'CRI FAIL : {error}')