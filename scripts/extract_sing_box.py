#!/usr/bin/env python3
"""Validate an official sing-box tar.gz and extract only its binary."""

import os
from pathlib import PurePosixPath
import shutil
import sys
import tarfile


class ArchiveError(ValueError):
    pass


def extract_binary(archive, destination, expected_member):
    with tarfile.open(archive, mode="r:gz") as package:
        selected = None
        for member in package:
            path = PurePosixPath(member.name)
            if path.is_absolute() or ".." in path.parts:
                raise ArchiveError("tar 包含不安全的成员路径")
            if member.issym() or member.islnk():
                raise ArchiveError("tar 不允许包含符号链接或硬链接")
            if not member.isfile() and not member.isdir():
                raise ArchiveError("tar 只允许包含普通文件和目录")
            if member.name == expected_member:
                if not member.isfile():
                    raise ArchiveError("sing-box 成员不是普通文件")
                if selected is not None:
                    raise ArchiveError("tar 包含重复的 sing-box 成员")
                selected = member
        if selected is None:
            raise ArchiveError("tar 中找不到预期的 sing-box 二进制")
        source = package.extractfile(selected)
        if source is None:
            raise ArchiveError("无法读取 sing-box 二进制")
        with source:
            fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o700)
            with os.fdopen(fd, "wb") as output:
                shutil.copyfileobj(source, output)
                output.flush()
                os.fsync(output.fileno())
        os.chmod(destination, 0o700)


def main():
    if len(sys.argv) != 4:
        print("用法：extract_sing_box.py ARCHIVE DESTINATION EXPECTED_MEMBER", file=sys.stderr)
        return 2
    try:
        extract_binary(sys.argv[1], sys.argv[2], sys.argv[3])
    except (ArchiveError, OSError, tarfile.TarError) as error:
        print("解包失败：{}".format(error), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
