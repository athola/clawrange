"""scripts/check_env.sh: .env must read the same in the shell and in compose."""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
CHECK = ROOT / "scripts" / "check_env.sh"
SHELLS = [s for s in ("bash", "dash") if shutil.which(s)]


def check(tmp_path, text: str | bytes, awk: str | None = None, **env: str):
    path = tmp_path / ".env"
    path.write_bytes(text if isinstance(text, bytes) else text.encode())
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    if awk:
        (bin_dir / "awk").symlink_to(shutil.which(awk) or awk)
    return subprocess.run(
        [str(CHECK), str(path)],
        capture_output=True,
        text=True,
        env={"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": "/home/x", **env},
        check=False,
        timeout=30,
    )


# Every one of these starts the stack today, so it must keep doing so.
GOOD = [
    "OPERATOR_NAME=Jane",
    "OPERATOR_NAME=",
    "OPERATOR_NAME=   ",
    'OPERATOR_NAME="Jane Doe"',
    "OPERATOR_NAME='Jane Doe'",
    'OPERATOR_NAME="Jane Doe"   # the owner',
    "PORT=3000 # a comment",
    "PORT=3000\t",
    "  export PORT=3000",
    "export PORT",
    "KEY=ab#cd",
    "KEY=#start",
    "KEY='pa$$w`rd(;&|<>\"'",
    'KEY="a;b&c|d (e)"',
    r'KEY="a\"b\$c"',
    "KEY=ab$",
    "KEY=100$%",
    "DIR=$HOME/state",
    "DIR=${HOME}/state",
    "DIR=~/state",
    "BASE=/srv\nDIR=$BASE/state\nTWO=${BASE}/x",
    "DIR=${NOPE:-/a b}/c",
    "URL=https://x.example/a?b=c*[d]{e,f}!",
    'PEM="line one\nline two & more\n"\nNEXT=1',
    "PEM='line one\nline $two'",
    "NAME=Zoë\nX=日本",
]


@pytest.mark.parametrize("text", GOOD)
def test_a_file_that_works_today_still_works(tmp_path, text):
    proc = check(tmp_path, text + "\nLAST=1\n")
    assert proc.returncode == 0, proc.stderr
    assert proc.stderr == ""
    # The premise: the shells do read it.
    for shell in SHELLS:
        run = subprocess.run(
            [shell, "-euc", f'. "{tmp_path}/.env"; echo "$LAST"'],
            capture_output=True,
            text=True,
            env={"PATH": "/usr/bin:/bin", "HOME": "/home/x"},
            cwd=tmp_path,
            check=False,
        )
        assert (run.returncode, run.stdout) == (0, "1\n"), run.stderr


# Files with these start today, with another value than the one written.
CHANGED = [
    "KEY=ab;",
    "KEY=ab;#1",
    "KEY=ab& # note",
    "KEY=pa$$word",
    'KEY="pa$$word"',
    "KEY=pa$0word",
    "KEY=pa$?word",
    "KEY=pa$#word",
    "KEY=pa$*word",
    'KEY="pa$@word"',
    "KEY=password$-",
    r"KEY=dom\user",
    r"KEY=a\ b",
]


@pytest.mark.parametrize("text", CHANGED)
@pytest.mark.parametrize("awk", ["awk", "mawk", "gawk"])
def test_a_value_the_shell_changes_is_named_but_not_refused(tmp_path, text, awk):
    if not shutil.which(awk):
        pytest.skip(f"{awk} missing")
    proc = check(tmp_path, f"A=1\n{text}\n", awk=awk)
    assert proc.returncode == 0
    assert proc.stderr.count("WARNING") == 1
    assert "line 2: KEY" in proc.stderr and "single quotes" in proc.stderr
    assert text.split("=")[1] not in proc.stderr


BAD = [
    "OPERATOR_NAME=Jane s3cret",
    "OPERATOR_NAME=Jane s3cret # c",
    "OPERATOR_NAME= s3cret",
    "OPERATOR_NAME = s3cret",
    "OPERATOR_NAME: s3cret",
    "OPERATOR_NAME='Jane' s3cret",
    "OPERATOR_NAME=ab;s3cret",
    "OPERATOR_NAME=ab&s3cret",
    "OPERATOR_NAME=ab|s3cret",
    "OPERATOR_NAME=ab>s3cret",
    "OPERATOR_NAME=ab(s3cret",
    "OPERATOR_NAME=ab)s3cret",
    "OPERATOR_NAME=ab$s3cret",
    "OPERATOR_NAME=ab${s3cret}",
    "OPERATOR_NAME=ab${s3cret",
    "OPERATOR_NAME=ab$1s3cret",
    "OPERATOR_NAME=$(s3cret)",
    'OPERATOR_NAME="$(s3cret)"',
    'OPERATOR_NAME="`s3cret`"',
    "OPERATOR_NAME=`s3cret`",
    "OPERATOR_NAME=${HOME:-$(s3cret)}",
    "OPERATOR_NAME=O's3cret",
    'OPERATOR_NAME=3.5" s3cret',
    'OPERATOR_NAME="s3cret',
    "OPERATOR_NAME='s3cret",
    'OPERATOR_NAME="s3cret\nB=1\nC="d e"',
    "OPERATOR_NAME=s3cret\\",
]


@pytest.mark.parametrize("text", BAD)
@pytest.mark.parametrize("awk", ["awk", "mawk", "gawk"])
def test_a_line_the_shell_would_trip_on_is_named(tmp_path, text, awk):
    if not shutil.which(awk):
        pytest.skip(f"{awk} missing")
    proc = check(tmp_path, f"# head\nA=1\n{text}\n", awk=awk)
    assert proc.returncode == 1
    assert "line 3: OPERATOR_NAME" in proc.stderr
    assert "s3cret" not in proc.stdout + proc.stderr
    assert proc.stderr.count("ERROR") == 1


def test_every_bad_line_is_reported_at_once(tmp_path):
    proc = check(tmp_path, "A=1 2\nB=ok\nC=3 4\n")
    assert re.findall(r"line (\d+): (\w+)", proc.stderr) == [("1", "A"), ("3", "C")]


def test_a_line_with_no_name_is_not_quoted_back(tmp_path):
    """It may be the second half of a wrapped secret."""
    proc = check(tmp_path, "A=1\nabcdef0123456789\n")
    assert proc.returncode == 1
    assert "line 2 " in proc.stderr and "abcdef" not in proc.stderr


def test_windows_line_breaks_are_named_once(tmp_path):
    proc = check(tmp_path, b"A=1\r\n\r\nB=2\r\n")
    assert proc.returncode == 1
    assert proc.stderr.count("ERROR") == 1 and "Windows" in proc.stderr


def test_a_missing_file_is_fine(tmp_path):
    assert subprocess.run([str(CHECK), str(tmp_path / "no")]).returncode == 0


def test_env_example_passes(tmp_path):
    assert check(tmp_path, (ROOT / ".env.example").read_text()).returncode == 0


def test_everything_that_sources_env_checks_it_first():
    sources = re.compile(r"\. (\./\.env\b|\"\$ENV_FILE\")")
    for path in [*ROOT.glob("scripts/*.sh"), *ROOT.glob("scripts/tests/*.sh")]:
        text = path.read_text()
        if hit := sources.search(text):
            assert re.search(
                r"check_env\.sh\"? (\.env|\"\$ENV_FILE\")", text[: hit.start()]
            ), path.name
