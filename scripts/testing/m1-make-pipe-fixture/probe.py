"""Exercise the original and candidate development entry with native Make pipes."""
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import os
import signal
import subprocess
import sys
import time


def fds(pid):
    proc = Path('/proc') / str(pid)
    result = {}
    try:
        for fd in (proc/'fd').iterdir():
            try:
                result[fd.name] = os.readlink(fd)
            except FileNotFoundError:
                pass
    except FileNotFoundError:
        pass
    return result


def exercise(source):
    text = source.read_text()
    with TemporaryDirectory(prefix='m1-make-pipe-') as location:
        root = Path(location)
        (root/'Makefile').write_text(text)
        (root/'bin').mkdir()
        binary = root/'bin/qs-apiserver'
        binary.write_text('#!/usr/bin/env python3\nimport time\nfrom pathlib import Path\nPath("fixture-ready").touch()\ntime.sleep(120)\n')
        binary.chmod(0o700)
        trace = {}
        env = {name:os.environ[name] for name in ('PATH','HOME','LANG') if name in os.environ}
        child = subprocess.Popen(['/usr/bin/make','-j4','ENV=dev','run-apiserver'], cwd=root, env=env,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 start_new_session=True)
        try:
            try:
                out, err = child.communicate(timeout=5)
            except subprocess.TimeoutExpired as error:
                trace['timeout'] = True
                out,err = error.output or b'',error.stderr or b''
            else:
                trace['timeout'] = False
            trace['initial_make_exit'] = child.poll()
            trace['stdout'] = out.decode(errors='replace')
            trace['stderr'] = err.decode(errors='replace')
            deadline = time.monotonic() + 3
            while not (root/'fixture-ready').exists() and time.monotonic() < deadline:
                time.sleep(.05)
            trace['fixture_ready'] = (root/'fixture-ready').exists()
            assert trace['fixture_ready']
            pid = int((root/'tmp/pids/apiserver.pid').read_text())
            assert (Path('/proc')/str(pid)/'cwd').resolve() == root
            assert b'./bin/qs-apiserver' in (Path('/proc')/str(pid)/'cmdline').read_bytes()
            trace['fixture_fds'] = fds(pid)
            trace['parent_fds'] = fds(child.pid)
            trace['capture_pipes'] = [os.readlink(f'/proc/self/fd/{fp.fileno()}') for fp in (child.stdout, child.stderr) if not fp.closed]
            os.kill(pid,signal.SIGTERM)
            if trace['timeout']:
                start=time.monotonic()
                child.communicate(timeout=5)
                trace['after_cleanup'] = [child.returncode, round(time.monotonic()-start, 3)]
        finally:
            try:
                os.killpg(child.pid,signal.SIGTERM)
            except ProcessLookupError:
                pass
            child.wait(timeout=6)
        return trace


original, rejected, corrected = (Path(p) for p in sys.argv[1:])
cases = {kind:exercise(path) for kind,path in [('original',original),('rejected',rejected),('corrected',corrected)]}
print(json.dumps({'make':subprocess.check_output(['/usr/bin/make','--version'],text=True).splitlines()[0], 'cases':cases},indent=2))
assert cases['rejected']['timeout'] and cases['rejected']['after_cleanup'][0] == 0
assert {fd for fd in cases['rejected']['fixture_fds'].values() if fd.startswith('pipe:')}
assert not cases['corrected']['timeout'] and cases['corrected']['initial_make_exit'] == 0
assert not any(fd.startswith('pipe:') for fd in cases['corrected']['fixture_fds'].values())
