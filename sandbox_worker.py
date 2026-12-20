"""Trusted tool entry point inside the container."""

from contextlib import contextmanager, suppress
import json
import os
import shutil
import stat
import sys
import uuid


WORKSPACE = "/workspace"
MAX_FILE_BYTES = 1024 * 1024
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
IMAGE_PATH = "/usr/local/bin:/usr/bin:/bin"


def workspace_parts(path):
    if not isinstance(path, str) or not path or "\0" in path or path.startswith("/"):
        raise ValueError("path must be a nonempty relative file path")
    parts = path.split("/")
    if ".." in parts:
        raise ValueError("parent path components are forbidden")
    if parts[-1] in ("", "."):
        raise ValueError("path must name a file")
    return [part for part in parts if part not in ("", ".")]


@contextmanager
def workspace_parent(path, create=False):
    *parents, filename = workspace_parts(path)
    directory = os.open(WORKSPACE, DIRECTORY_FLAGS)
    try:
        for part in parents:
            if create:
                try:
                    os.mkdir(part, mode=0o700, dir_fd=directory)
                except FileExistsError:
                    pass
            child = os.open(part, DIRECTORY_FLAGS, dir_fd=directory)
            os.close(directory)
            directory = child
        yield directory, filename
    finally:
        os.close(directory)


def seed_workspace(files):
    for path, content in files.items():
        with workspace_parent(path, create=True) as (directory, filename):
            fd = os.open(
                filename,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
                dir_fd=directory,
            )
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as file:
                file.write(content)


def read_file(path):
    with workspace_parent(path) as (directory, filename):
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(filename, flags, dir_fd=directory)
        with os.fdopen(fd, "rb") as file:
            if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                raise ValueError("path must name a regular file")
            content = file.read(MAX_FILE_BYTES + 1)
    if len(content) > MAX_FILE_BYTES:
        raise ValueError("file exceeds the 1 MiB read limit")
    return content.decode("utf-8")


def write_file(path, content):
    data = content.encode("utf-8")
    if len(data) > MAX_FILE_BYTES:
        raise ValueError("content exceeds the 1 MiB write limit")
    with workspace_parent(path, create=True) as (directory, filename):
        try:
            existing = os.stat(filename, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISREG(existing.st_mode):
                raise ValueError("destination must be a regular file")

        temporary = f".agentbox-{uuid.uuid4().hex}.tmp"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        fd = os.open(temporary, flags, 0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, "wb") as file:
                file.write(data)
            os.replace(temporary, filename, src_dir_fd=directory, dst_dir_fd=directory)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(temporary, dir_fd=directory)


def exec_command(argv):
    executable = shutil.which(argv[0], path=IMAGE_PATH)
    if executable is None:
        print(f"{argv[0]}: executable is unavailable in the sandbox", file=sys.stderr)
        return 127
    os.dup2(sys.stdout.fileno(), sys.stderr.fileno())
    try:
        os.execve(executable, argv, {
            "PATH": IMAGE_PATH,
            "LANG": "C.UTF-8",
            "HOME": WORKSPACE,
        })
    except OSError as error:
        print(f"{argv[0]}: {error.strerror}", file=sys.stderr)
        return 126


def main():
    if sys.argv[1] == "shell":
        return exec_command(sys.argv[2:])
    try:
        request = json.load(sys.stdin)
        if sys.argv[1] == "seed":
            seed_workspace(request)
            result = ""
        elif sys.argv[1] == "read_file":
            result = read_file(request["path"])
        elif sys.argv[1] == "write_file":
            write_file(request["path"], request["content"])
            result = "File written."
        else:
            raise ValueError("unknown worker operation")
        response = {"ok": True, "result": result}
    except OSError as error:
        response = {"ok": False, "result": error.strerror or str(error)}
    except ValueError as error:
        response = {"ok": False, "result": str(error)}
    print(json.dumps(response))


if __name__ == "__main__":
    sys.exit(main())
