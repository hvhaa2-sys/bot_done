import hashlib
import subprocess

import pytest

from tools.overlay_release import release


def test_overlay_contains_only_selected_committed_files(tmp_path):
    repo, out = tmp_path / "repo", tmp_path / "pilot-new"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org",
                                        *args], cwd=repo).decode().strip()

    git("init", "-q")
    a, b, c = (repo / s for s in ("one.py", "two.py", "old.py"))
    a.write_bytes(b"before")
    c.write_bytes(b"removed")
    (repo / "extra").write_bytes(b"no")
    git("add", ".")
    git("commit", "-qm", "before")
    before = git("rev-parse", "HEAD")
    a.write_bytes(b"after")
    b.write_bytes(b"new")
    c.unlink()
    git("add", "-A")
    git("commit", "-qm", "after")
    files = [p.name for p in (a, b, c)]
    def build(dest):
        return release(repo, "buff-sales:old", before, "HEAD", files, dest)

    build(out)
    assert sorted(p.name for p in (out / "payload").iterdir()) == ["one.py", "two.py"]
    assert (out / "payload/one.py").read_bytes() == b"after"
    assert (out / "before.absent").read_text() == "two.py\n"
    assert (out / "after.absent").read_text() == "old.py\n"
    for stage, values in [("before", {"one.py": b"before", "old.py": b"removed"}),
                          ("after", {"one.py": b"after", "two.py": b"new"})]:
        sums = (out / f"{stage}.sha256").read_text().splitlines()
        assert sorted(sums) == sorted(f"{hashlib.sha256(data).hexdigest()}  {name}" for name, data in values.items())
    for script in out.glob("*.sh"):
        subprocess.run(["sh", "-n", script], check=True)
    assert "docker run -i" in (out / "rehearse.sh").read_text()
    assert "before=old" in (out / "activate.sh").read_text()
    assert git("rev-parse", "HEAD") in (out / "SOURCE").read_text()
    assert (out / "Dockerfile").read_text().startswith("FROM buff-sales:old\n")
    a.write_bytes(b"dirty")
    with pytest.raises(ValueError, match="незакоммиченные"):
        build(tmp_path / "another")
    assert not (tmp_path / "another").exists()
