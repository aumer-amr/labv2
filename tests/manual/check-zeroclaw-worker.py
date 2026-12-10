"""Exercise the pinned ZeroClaw worker image with only disposable repository data."""

import os
from pathlib import Path
import subprocess
import tempfile

IMAGE = "labv2-zeroclaw-test:0.9.0"
COMMON = ["docker", "run", "--rm", "-i", "--network", "none", "--read-only",
          "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--pids-limit", "32",
          "--memory", "256m", "--user", f"{os.getuid()}:{os.getgid()}",
          "--tmpfs", "/tmp:rw,nosuid,nodev,size=16m", "--workdir", "/work"]

FIRST = """
import os
from pathlib import Path
import subprocess
import sys
import time

assert os.geteuid() != 0
assert not Path('/var/run/secrets/kubernetes.io/serviceaccount/token').exists()
assert not Path('/var/run/docker.sock').exists()
assert not any('TOKEN' in key or 'API_KEY' in key for key in os.environ)
assert set(os.listdir('/sys/class/net')) == {'lo'}
assert subprocess.check_output(['zeroclaw', '--version'], text=True).split()[:2] == ['zeroclaw', '0.9.0']
assert Path('input').read_text() == 'approved fixture'
Path('result').write_text('verified fixture')
assert subprocess.check_output(['/bin/sh', '-c', 'cat result'], text=True) == 'verified fixture'
# Cancellation must stop the running child even if it owns a separate process group.
child = subprocess.Popen([sys.executable, '-c',
    "import time; from pathlib import Path; time.sleep(3); Path('orphan-write').touch()"],
    start_new_session=True)
print('child started', flush=True)
child.wait()
"""

SECOND = """
from pathlib import Path
import time
time.sleep(3.2)
assert Path('result').read_text() == 'verified fixture'
assert not Path('orphan-write').exists()
assert sorted(p.name for p in Path('.').iterdir()) == ['input', 'result']
print('Recovered one result after cancellation')
"""


def main():
    if os.getuid() == 0:
        raise SystemExit("Run this fixture as a non-root user")
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        work = root / "repo"
        work.mkdir()
        (work / "input").write_text("approved fixture")
        cidfile = root / "container-id"
        mount = ["--mount", f"type=bind,src={work},dst=/work"]
        first = subprocess.Popen(COMMON + mount + ["--cidfile", str(cidfile), IMAGE, "python3", "-c", FIRST],
                                 stdout=subprocess.PIPE, text=True)
        try:
            if first.stdout.readline().strip() != "child started":
                raise RuntimeError("Worker fixture did not start its child")
        finally:
            if cidfile.exists():
                subprocess.run(["docker", "kill", cidfile.read_text().strip()],
                               check=False, stdout=subprocess.DEVNULL)
            first.wait(timeout=15)
        if first.returncode != 137:
            raise RuntimeError(f"Unexpected cancellation exit code {first.returncode}")
        subprocess.run(COMMON + mount + [IMAGE, "python3", "-c", SECOND], check=True, timeout=30)


if __name__ == "__main__":
    main()
