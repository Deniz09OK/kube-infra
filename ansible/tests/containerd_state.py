"""Exercise the startup config/socket proof without a host service or root."""

import os
from pathlib import Path
import runpy
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch


def main():
    here = Path(__file__).resolve().parent
    verify = runpy.run_path(str(here / '../roles/common/files/containerd-state.py'))['verify']
    fstat = os.fstat
    with TemporaryDirectory(prefix='sec65-containerd-') as name:
        root = Path(name)
        config = root / 'config.toml'
        expected = b'fixture config\n'
        config.write_bytes(expected)
        config.chmod(0o644)
        proc = root / '42'
        (proc / 'net').mkdir(parents=True)
        (proc / 'fd').mkdir()
        (proc / 'cmdline').write_bytes(b'/usr/bin/containerd\0')
        (root / 'containerd').touch()
        (proc / 'exe').symlink_to(root / 'containerd')
        (proc / 'fd/2').symlink_to('socket:[317]')
        (proc / 'net/unix').write_text('header\nnum ref prot 00010000 0001 01 317 /run/containerd/containerd.sock\n')
        started = config.stat().st_ctime_ns // 1000 + 1_000_000

        def root_owned(fd):
            data = fstat(fd)
            return SimpleNamespace(st_uid=0, st_gid=0, st_mode=data.st_mode,
                                   st_dev=data.st_dev, st_ino=data.st_ino,
                                   st_ctime_ns=data.st_ctime_ns, st_mtime_ns=data.st_mtime_ns)

        with patch.dict(verify.__globals__, {'PROC': root, 'CONFIG': config}), \
             patch('subprocess.run') as systemctl, patch('os.fstat', side_effect=root_owned), \
             patch('subprocess.check_output', return_value='containerd v2.4.2') as version:
            for case, argv, timestamp, data, pids, error in (
                ('chargé', b'/usr/bin/containerd\0', started, expected, [42, 42], None),
                ('configuration ignorée', b'/usr/bin/containerd\0--config\0/elsewhere\0', started, expected, [42], 'commande'),
                ('modifié après démarrage', b'/usr/bin/containerd\0', started - 2_000_000, expected, [42], 'configuration'),
                ('pause divergente', b'/usr/bin/containerd\0', started, b'autre conf', [42], 'configuration'),
                ('service remplacé', b'/usr/bin/containerd\0', started, expected, [42, 43], 'socket'),
            ):
                (proc / 'cmdline').write_bytes(argv)
                with patch.dict(verify.__globals__, {'unit_property': lambda key: pids.pop(0) if key == 'MainPID' else timestamp}):
                    try:
                        verify(data)
                    except ValueError as exc:
                        assert error and error in str(exc), (case, exc)
                    else:
                        assert error is None, case
                    print(f'{case}: résultat attendu')
            assert all(call.args[0] == ['systemctl', 'is-active', '--quiet', 'containerd'] for call in systemctl.call_args_list)
            assert all(call.args[0] == [proc / 'exe', '--version'] for call in version.call_args_list)


if __name__ == '__main__':
    sys.exit(main())
