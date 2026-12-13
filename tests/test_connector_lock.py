"""The connector image installs a fully pinned, hashed lock (review S2).

`pip install --require-hashes --no-deps` refuses an unhashed line and never
fetches a package the lock leaves out, so the lock must hold every pin from
requirements.in with at least one hash per package.
"""

import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONNECTOR = os.path.join(ROOT, "connector")


def _read(name: str) -> str:
    with open(os.path.join(CONNECTOR, name)) as f:
        return f.read()


def _pins(text: str) -> dict[str, str]:
    found = re.findall(r"^([A-Za-z0-9_.-]+)==([^\s;\\]+)", text, re.M)
    return {name.lower(): version for name, version in found}


def test_lock_keeps_every_top_level_pin():
    top, lock = _pins(_read("requirements.in")), _pins(_read("requirements.txt"))
    assert top, "requirements.in pins nothing"
    for name, version in top.items():
        assert lock.get(name) == version, f"{name}: run make connector-lock"


def test_every_locked_package_carries_a_hash():
    blocks = re.split(r"\n(?=[A-Za-z0-9_.-]+==)", _read("requirements.txt"))
    packages = [b for b in blocks if re.match(r"[A-Za-z0-9_.-]+==", b)]
    assert len(packages) > 10, "lock lost its indirect dependencies"
    for block in packages:
        assert "--hash=sha256:" in block, block.splitlines()[0]


def test_image_installs_only_what_the_lock_hashes():
    dockerfile = _read("Dockerfile")
    assert "--require-hashes" in dockerfile and "--no-deps" in dockerfile
