"""Собрать локальный оверлей из двух ревизий git для выпуска продажника."""
from __future__ import annotations

import argparse
import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import tarfile
import tempfile

TEMPLATES = Path(__file__).resolve().parents[1] / "docs/release-template"
TAG = re.compile(r"[\w][\w.-]{0,127}", re.ASCII)


def git(repo, *args):
    return subprocess.run(["git", "--literal-pathspecs", *args], cwd=repo, check=True, stdout=subprocess.PIPE).stdout


def snapshot(repo, revision, files):
    tree = git(repo, "ls-tree", "-z", revision, "--", *files)
    paths = []
    for entry in tree.rstrip(b"\0").split(b"\0") if tree else ():
        meta, name = entry.split(b"\t", 1)
        if meta.split()[0] not in (b"100644", b"100755"):
            raise ValueError(f"Нужен обычный файл: {name.decode()}")
        paths.append(name.decode())
    if not paths:
        return {}
    archive = git(repo, "archive", "--format=tar", revision, "--", *paths)
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        return {name: (tar.extractfile(name).read(), tar.getmember(name).mode) for name in paths}


def write_snapshot(folder, stage, files, contents):
    sums, missing = [], []
    for name in files:
        if name not in contents:
            missing.append(name + "\n")
            continue
        data, mode = contents[name]
        sums.append(f"{hashlib.sha256(data).hexdigest()}  {name}\n")
        if stage == "after":
            path = folder / "payload" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            path.chmod(mode & 0o777)
    (folder / f"{stage}.sha256").write_text("".join(sums))
    (folder / f"{stage}.absent").write_text("".join(missing))


def release(repo: Path, base: str, before: str, after: str, files: list[str], out: Path):
    image, sep, tag = base.rpartition(":")
    if not sep or not re.fullmatch(r"[a-z0-9][a-z0-9./:_-]*", image) or not TAG.fullmatch(tag):
        raise ValueError("Укажите базовый образ с тегом.")
    if not TAG.fullmatch(out.name) or tag == out.name:
        raise ValueError("Имя каталога должно быть новым тегом образа.")
    if out.exists() or out.is_symlink():
        raise ValueError("Каталог выпуска уже существует.")
    if git(repo, "status", "--porcelain", "--untracked-files=all"):
        raise ValueError("В рабочем дереве есть незакоммиченные изменения.")
    paths = sorted(set(files))
    if not paths or any(not n or n.startswith(("/", "-")) or PurePosixPath(n).as_posix() != n
                        or ".." in PurePosixPath(n).parts or any(c in n for c in "\n\r\\\0") for n in paths):
        raise ValueError("Укажите пути файлов относительно корня репозитория.")
    commits = [git(repo, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}").decode().strip()
               for ref in (before, after)]
    old, new = (snapshot(repo, sha, paths) for sha in commits)
    if missing := set(paths) - old.keys() - new.keys():
        raise ValueError(f"Файла нет в обеих ревизиях: {sorted(missing)[0]}")
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out.parent) as tmp:
        folder = Path(tmp) / "release"
        folder.mkdir()
        write_snapshot(folder, "before", paths, old)
        write_snapshot(folder, "after", paths, new)
        lines = [f"FROM {base}"]
        if new:
            lines.append("COPY --chown=10001:10001 payload/ /app/")
        if deleted := sorted(old.keys() - new.keys()):
            lines.append("RUN " + json.dumps(["rm", "-f", "--", *["/app/" + n for n in deleted]], ensure_ascii=False))
        (folder / "Dockerfile").write_text("\n".join(lines) + "\n")
        (folder / "SOURCE").write_text(f"commit={commits[1]}\nbefore={commits[0]}\nbase={base}\n")
        for name in ("activate.sh", "rehearse.sh", "rollback.sh"):
            template = (TEMPLATES / (name + ".in")).read_text()
            script = template.replace("@IMAGE@", image).replace("@BASE_TAG@", tag)
            path = folder / name
            path.write_text(script)
            path.chmod(0o755)
        for name in ("smoke.py", "live_check.py"):
            shutil.copyfile(TEMPLATES / name, folder / name)
        folder.rename(out)
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True)
    parser.add_argument("--before", required=True)
    parser.add_argument("--after", default="HEAD")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("files", nargs="+")
    args = parser.parse_args()
    repo = Path(git(Path.cwd(), "rev-parse", "--show-toplevel").decode().strip())
    try:
        print(release(repo, args.base, args.before, args.after, args.files, args.out.resolve()))
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
