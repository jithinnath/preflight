import os
import re
import stat
from collections.abc import Generator, Iterator
from contextlib import closing, contextmanager
from heapq import nsmallest
from itertools import islice
from pathlib import Path
from time import monotonic
from typing import ClassVar, TypedDict

from pathspec import GitIgnoreSpec
from pydantic import BaseModel, ConfigDict, Field

from preflight.tools.models import Tool, ToolPurpose
from preflight.tools.registry import ToolRegistry

type IgnoreRules = tuple[tuple[str, GitIgnoreSpec], ...]


class SearchMatch(TypedDict):
    path: str
    line: int
    content: str


class ListFilesInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    directory: str = Field(description="Directory relative to the repository root")


class SearchCodeInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    query: str = Field(
        min_length=1,
        max_length=500,
        description="Case-insensitive literal text to find",
    )
    directory: str = Field(
        default=".", description="Repository-relative directory to search recursively"
    )


class ReadFileInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    path: str = Field(description="File path relative to the repository root")


class RepositoryTools:
    ALLOWED_EXTENSIONS: ClassVar[set[str]] = {
        ".py",
        ".java",
        ".js",
        ".ts",
        ".jsx",
        ".tsx",
        ".go",
        ".rs",
        ".sql",
        ".md",
        ".html",
        ".css",
    }
    BLOCKED_DIRECTORIES: ClassVar[set[str]] = {
        ".git",
        ".venv",
        "venv",
        "env",
        "node_modules",
        "__pycache__",
        "dist",
        "build",
        "vendor",
        "site-packages",
        "bower_components",
        "third_party",
        "secrets",
    }
    BLOCKED_FILES: ClassVar[set[str]] = {
        "secrets.py",
        "credentials.py",
        "credentials.json",
        "secrets.json",
    }
    SENSITIVE_NAME = re.compile(
        r"(?:^|[._ -])(?:secrets?|credentials?|passwords?|tokens?|"
        r"api[._ -]?keys?|private[._ -]?keys?|id_rsa|id_ed25519)(?:$|[._ -])"
    )
    MAX_FILE_SIZE = 50_000
    MAX_IGNORE_SIZE = 64_000
    MAX_LIST_RESULTS = 200
    MAX_SEARCH_RESULTS = 30
    MAX_QUERY_LENGTH = 500
    MAX_PATH_LENGTH = 1024
    MAX_PATH_DEPTH = 64
    TIMEOUT_SECONDS = 3.0

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root).resolve()
        if not self.root.is_dir():
            raise ValueError("Invalid repository directory")

    @staticmethod
    def _check_time(deadline: float) -> None:
        if monotonic() >= deadline:
            raise TimeoutError("Repository operation timed out")

    def _parts(self, path: str) -> tuple[str, ...]:
        if not path or len(path) > self.MAX_PATH_LENGTH or "\x00" in path:
            raise ValueError("Invalid repository path")
        candidate = Path(path)
        if candidate.is_absolute() or ".." in candidate.parts:
            raise PermissionError("Expected a path within the repository")
        if len(candidate.parts) > self.MAX_PATH_DEPTH:
            raise ValueError("Repository path is too deep")
        return candidate.parts

    @contextmanager
    def _open(
        self, parent: int | None, name: str | Path, *, directory: bool
    ) -> Generator[int, None, None]:
        # Resolve each component against an open directory, without following links.
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        if directory:
            flags |= os.O_DIRECTORY
        fd = os.open(name, flags, dir_fd=parent)
        try:
            info = os.fstat(fd)
            if not directory and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
                raise PermissionError("Expected a regular file with one link")
            yield fd
        finally:
            os.close(fd)

    def _read(self, parent: int, name: str, limit: int, deadline: float) -> str:
        self._check_time(deadline)
        with (
            self._open(parent, name, directory=False) as fd,
            open(fd, "rb", closefd=False) as file,
        ):
            content = file.read(limit + 1)
        self._check_time(deadline)
        if len(content) > limit:
            raise ValueError("File exceeds maximum allowed size")
        if b"\x00" in content:
            raise ValueError("Expected a text file")
        return content.decode("utf-8")

    def _ignore_rules(
        self, fd: int, prefix: str, rules: IgnoreRules, deadline: float
    ) -> IgnoreRules:
        try:
            info = os.stat(".gitignore", dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            return rules
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return rules

        content = self._read(fd, ".gitignore", self.MAX_IGNORE_SIZE, deadline)
        spec = GitIgnoreSpec.from_lines(content.splitlines())
        self._check_time(deadline)
        return (*rules, (prefix, spec))

    def _allowed_name(self, name: str) -> bool:
        normalized = name.casefold()
        return (
            not normalized.startswith(".")
            and normalized not in self.BLOCKED_DIRECTORIES
            and normalized not in self.BLOCKED_FILES
            and not self.SENSITIVE_NAME.search(normalized)
        )

    def _allowed_entry(
        self, name: str, info: os.stat_result, relative: str, rules: IgnoreRules
    ) -> bool:
        if stat.S_ISDIR(info.st_mode):
            ignore_path = relative + "/"
        elif (
            stat.S_ISREG(info.st_mode)
            and info.st_nlink == 1
            and Path(name).suffix.lower() in self.ALLOWED_EXTENSIONS
        ):
            ignore_path = relative
        else:
            return False

        ignored = False
        for base, spec in rules:
            match = spec.check_file(ignore_path[len(base) :]).include
            if match is not None:
                ignored = match
        return not ignored

    def _entry_info(self, fd: int, name: str, deadline: float) -> os.stat_result:
        # Match actual spelling so filesystem aliases cannot bypass ignore rules.
        with os.scandir(fd) as entries:
            for entry in entries:
                self._check_time(deadline)
                if entry.name == name:
                    return entry.stat(follow_symlinks=False)
        raise FileNotFoundError("Requested path does not exist")

    @contextmanager
    def _directory(
        self,
        fd: int,
        parts: tuple[str, ...],
        prefix: str,
        rules: IgnoreRules,
        deadline: float,
    ) -> Generator[tuple[int, str, IgnoreRules], None, None]:
        self._check_time(deadline)
        if not parts:
            yield fd, prefix, rules
            return

        rules = self._ignore_rules(fd, prefix, rules, deadline)
        name = parts[0]
        if not self._allowed_name(name):
            raise PermissionError("Path is not allowed")
        info = self._entry_info(fd, name, deadline)
        relative = prefix + name
        if not self._allowed_entry(name, info, relative, rules):
            raise PermissionError("Path is not allowed")
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError("Expected a directory")
        with (
            self._open(fd, name, directory=True) as child,
            self._directory(child, parts[1:], relative + "/", rules, deadline) as target,
        ):
            yield target

    def _entries(
        self, fd: int, prefix: str, rules: IgnoreRules, deadline: float
    ) -> Iterator[tuple[str, bool]]:
        with os.scandir(fd) as entries:
            for entry in entries:
                self._check_time(deadline)
                if not self._allowed_name(entry.name):
                    continue
                try:
                    info = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                relative = prefix + entry.name
                if len(relative) > self.MAX_PATH_LENGTH or prefix.count("/") >= self.MAX_PATH_DEPTH:
                    continue
                if self._allowed_entry(entry.name, info, relative, rules):
                    directory = stat.S_ISDIR(info.st_mode)
                    if directory or info.st_size <= self.MAX_FILE_SIZE:
                        yield entry.name, directory

    def list_files(self, directory: str) -> list[str]:
        parts = self._parts(directory)
        deadline = monotonic() + self.TIMEOUT_SECONDS
        with (
            self._open(None, self.root, directory=True) as root,
            self._directory(root, parts, "", (), deadline) as (fd, prefix, rules),
        ):
            rules = self._ignore_rules(fd, prefix, rules, deadline)
            entries = nsmallest(self.MAX_LIST_RESULTS, self._entries(fd, prefix, rules, deadline))
            self._check_time(deadline)
            return [prefix + name + ("/" if is_dir else "") for name, is_dir in entries]

    def read_file(self, path: str) -> str:
        parts = self._parts(path)
        if not parts:
            raise ValueError("Expected a file")
        name = parts[-1]
        if not self._allowed_name(name):
            raise PermissionError("Path is not allowed")

        deadline = monotonic() + self.TIMEOUT_SECONDS
        with (
            self._open(None, self.root, directory=True) as root,
            self._directory(root, parts[:-1], "", (), deadline) as (fd, prefix, rules),
        ):
            rules = self._ignore_rules(fd, prefix, rules, deadline)
            info = self._entry_info(fd, name, deadline)
            if not self._allowed_entry(name, info, prefix + name, rules):
                raise PermissionError("Path is not allowed")
            if stat.S_ISDIR(info.st_mode):
                raise ValueError("Expected a file")
            return self._read(fd, name, self.MAX_FILE_SIZE, deadline)

    def _matches(
        self, fd: int, prefix: str, rules: IgnoreRules, query: str, deadline: float
    ) -> Generator[SearchMatch, None, None]:
        rules = self._ignore_rules(fd, prefix, rules, deadline)
        for name, directory in self._entries(fd, prefix, rules, deadline):
            relative = prefix + name
            if directory:
                try:
                    with self._open(fd, name, directory=True) as child:
                        yield from self._matches(child, relative + "/", rules, query, deadline)
                except (FileNotFoundError, NotADirectoryError):
                    continue
            else:
                try:
                    content = self._read(fd, name, self.MAX_FILE_SIZE, deadline)
                except TimeoutError:
                    raise
                except (OSError, ValueError):
                    continue

                for line_number, line in enumerate(content.splitlines(), start=1):
                    self._check_time(deadline)
                    if query in line.lower():
                        yield {
                            "path": relative,
                            "line": line_number,
                            "content": line.strip()[:500],
                        }

    def search_code(self, query: str, directory: str = ".") -> list[SearchMatch]:
        if not query.strip() or len(query) > self.MAX_QUERY_LENGTH:
            raise ValueError("Expected a non-blank search query within the size limit")

        parts = self._parts(directory)
        deadline = monotonic() + self.TIMEOUT_SECONDS
        with (
            self._open(None, self.root, directory=True) as root,
            self._directory(root, parts, "", (), deadline) as (fd, prefix, rules),
            closing(self._matches(fd, prefix, rules, query.lower(), deadline)) as matches,
        ):
            results = list(islice(matches, self.MAX_SEARCH_RESULTS))
        self._check_time(deadline)
        return results


def register_repository_tools(registry: ToolRegistry, repository: RepositoryTools) -> None:

    registry.register(
        Tool.from_pydantic(
            name="list_files",
            description=(
                "List up to 200 eligible immediate children of a repository-relative "
                "directory. Use '.' for root orientation. Directories end in '/'."
            ),
            input_model=ListFilesInput,
            purpose=ToolPurpose.REPOSITORY_EVIDENCE,
            operation=lambda arguments: repository.list_files(arguments.directory),
        )
    )

    registry.register(
        Tool.from_pydantic(
            name="search_code",
            description=(
                "Find up to 30 case-insensitive literal line matches in eligible files. "
                "Scope recursively to a relevant directory when known. "
                "Returns repository-relative paths, line numbers and excerpts."
            ),
            input_model=SearchCodeInput,
            purpose=ToolPurpose.REPOSITORY_EVIDENCE,
            operation=lambda arguments: repository.search_code(
                arguments.query, arguments.directory
            ),
        )
    )

    registry.register(
        Tool.from_pydantic(
            name="read_file",
            description=(
                "Read an eligible UTF-8 file up to 50,000 bytes by repository-relative path."
            ),
            input_model=ReadFileInput,
            purpose=ToolPurpose.REPOSITORY_EVIDENCE,
            operation=lambda arguments: repository.read_file(arguments.path),
        )
    )
