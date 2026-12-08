import os

import pytest

from preflight.tools.repository import RepositoryTools


@pytest.fixture
def repository(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    return root, RepositoryTools(root)


def test_list_read_and_literal_search(repository):
    root, tools = repository
    (root / "src").mkdir()
    (root / "src" / "main.py").write_text("plain\n  A.*B  \naxb\n")
    (root / "README.md").write_text("Overview\n")
    (root / "photo.png").write_bytes(b"image")

    assert tools.list_files(".") == ["README.md", "src/"]
    assert tools.list_files("src") == ["src/main.py"]
    assert tools.read_file("src/main.py") == "plain\n  A.*B  \naxb\n"
    assert tools.search_code("a.*b") == [{"path": "src/main.py", "line": 2, "content": "A.*B"}]
    assert tools.search_code("--hidden") == []


@pytest.mark.parametrize("path", ["../outside.py", "src/../safe.py", "/tmp/outside.py"])
def test_rejects_traversal_and_absolute_paths(repository, path):
    root, tools = repository
    (root / "src").mkdir()
    (root / "safe.py").touch()
    (root.parent / "outside.py").touch()

    with pytest.raises(PermissionError):
        tools.read_file(path)
    with pytest.raises(PermissionError):
        tools.list_files(path)


def test_missing_wrong_type_and_invalid_paths(repository):
    root, tools = repository
    (root / "valid.py").touch()
    (root / "src").mkdir()
    for operation in (tools.read_file, tools.list_files):
        with pytest.raises(FileNotFoundError):
            operation("missing.py")
        for invalid in ("", "bad\x00.py"):
            with pytest.raises(ValueError):
                operation(invalid)

    with pytest.raises(ValueError):
        tools.read_file("src")
    with pytest.raises(ValueError):
        tools.list_files("valid.py")
    with pytest.raises(ValueError):
        tools.search_code("")


def test_rejects_links_and_special_files(repository):
    root, tools = repository
    outside = root.parent / "outside"
    outside.mkdir()
    secret = outside / "leak.py"
    secret.write_text("needle")
    (root / "actual").mkdir()
    (root / "actual" / "safe.py").write_text("needle")
    (root / "external.py").symlink_to(secret)
    (root / "external").symlink_to(outside, target_is_directory=True)
    (root / "internal").symlink_to(root / "actual", target_is_directory=True)
    (root / "internal.py").symlink_to(root / "actual" / "safe.py")
    (root / "broken.py").symlink_to(outside / "missing.py")
    os.link(secret, root / "hardlink.py")
    os.mkfifo(root / "pipe.py")

    assert tools.list_files(".") == ["actual/"]
    for path in (
        "external.py",
        "external/leak.py",
        "internal.py",
        "internal/safe.py",
        "broken.py",
        "hardlink.py",
        "pipe.py",
    ):
        with pytest.raises(PermissionError):
            tools.read_file(path)
    with pytest.raises(PermissionError):
        tools.list_files("external")
    assert [match["path"] for match in tools.search_code("needle")] == ["actual/safe.py"]


def test_ignore_rules_cannot_override_access_policy(repository):
    root, tools = repository
    (root / ".gitignore").write_text("*.md\nignored/\n!credentials.py\n")
    (root / "src").mkdir()
    (root / "src" / ".gitignore").write_text("!/keep.md\n")
    paths = (
        ".hidden.py",
        "credentials.py",
        "app-secrets.ts",
        "src/private_key.go",
        "node_modules/lib.js",
        "vendor/lib.go",
        ".private/test.py",
        "cert.pem",
        "ignored/file.py",
        "README.md",
        "src/keep.md",
        "src/drop.md",
    )
    for name in paths:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("needle")

    assert tools.list_files(".") == ["src/"]
    assert tools.list_files("src") == ["src/keep.md"]
    assert tools.read_file("src/keep.md") == "needle"
    assert [match["path"] for match in tools.search_code("needle")] == ["src/keep.md"]
    for name in paths:
        if name != "src/keep.md":
            with pytest.raises(PermissionError):
                tools.read_file(name)


def test_size_and_text_limits(repository):
    root, tools = repository
    (root / "exact.py").write_bytes(b"a" * tools.MAX_FILE_SIZE)
    (root / "large.py").write_bytes(b"needle" + b"a" * tools.MAX_FILE_SIZE)
    (root / "binary.py").write_bytes(b"needle\x00")
    (root / "invalid.py").write_bytes(b"needle\xff")

    assert len(tools.read_file("exact.py")) == tools.MAX_FILE_SIZE
    assert "large.py" not in tools.list_files(".")
    for name in ("large.py", "binary.py", "invalid.py"):
        with pytest.raises(ValueError):
            tools.read_file(name)
    assert tools.search_code("needle") == []


def test_oversized_ignore_file_causes_repository_operations_to_fail_closed(repository, monkeypatch):
    root, tools = repository
    monkeypatch.setattr(tools, "MAX_IGNORE_SIZE", 5)
    (root / ".gitignore").write_text("hidden.py\n")
    (root / "hidden.py").write_text("needle")

    for operation, argument in (
        (tools.list_files, "."),
        (tools.read_file, "hidden.py"),
        (tools.search_code, "needle"),
    ):
        with pytest.raises(ValueError, match="File exceeds maximum allowed size"):
            operation(argument)


def test_result_limits(repository, monkeypatch):
    root, tools = repository
    monkeypatch.setattr(tools, "MAX_LIST_RESULTS", 2)
    monkeypatch.setattr(tools, "MAX_SEARCH_RESULTS", 3)
    for name in ("c.py", "b.py", "a.py"):
        (root / name).write_text(("needle" + "a" * 600 + "\n") * 2)

    assert tools.list_files(".") == ["a.py", "b.py"]
    results = tools.search_code("needle")
    assert len(results) == 3
    assert all(len(match["content"]) == 500 for match in results)


@pytest.mark.parametrize(
    ("operation", "argument"),
    [("list_files", "."), ("search_code", "needle"), ("read_file", "a.py")],
)
def test_deadline(repository, monkeypatch, operation, argument):
    root, tools = repository
    (root / "a.py").write_text("needle")
    monkeypatch.setattr(tools, "TIMEOUT_SECONDS", 0)

    with pytest.raises(TimeoutError):
        getattr(tools, operation)(argument)


def test_scoped_search_keeps_repository_paths_and_inherited_ignore_rules(repository):
    root, tools = repository
    (root / ".gitignore").write_text("blocked/\n*.md\n")
    for directory in ("src", "other", "blocked"):
        (root / directory).mkdir()
        (root / directory / "file.py").write_text("needle\n")
        (root / directory / "readme.md").write_text("needle\n")
    (root / "src" / ".gitignore").write_text("!readme.md\n")

    assert {match["path"] for match in tools.search_code("needle", "src")} == {
        "src/file.py",
        "src/readme.md",
    }
    for directory in ("blocked", "../outside"):
        with pytest.raises(PermissionError):
            tools.search_code("needle", directory)
