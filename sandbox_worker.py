"""File operations executed inside the container."""

from contextlib import contextmanager
import json
import os
import stat
import sys


WORKSPACE = "/workspace"
MAX_READ_BYTES = 1024 * 1024
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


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
            content = file.read(MAX_READ_BYTES + 1)
    if len(content) > MAX_READ_BYTES:
        raise ValueError("file exceeds the 1 MiB read limit")
    return content.decode("utf-8")


def main():
    try:
        request = json.load(sys.stdin)
        if sys.argv[1] == "seed":
            seed_workspace(request)
            result = ""
        elif sys.argv[1] == "read_file":
            result = read_file(request)
        else:
            raise ValueError("unknown worker operation")
        response = {"ok": True, "result": result}
    except OSError as error:
        response = {"ok": False, "result": error.strerror or str(error)}
    except ValueError as error:
        response = {"ok": False, "result": str(error)}
    print(json.dumps(response))


if __name__ == "__main__":
    main()
