"""OKF v0.3 出力（okf_writer / CLI連携 / コミット取得）のテスト。"""

import sys
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from g2m_export.cli import main, resolve_output_format
from g2m_export.git_utils import get_current_commit
from g2m_export.okf_writer import OkfWriter, concept_relative_path

COMMIT = "0123456789abcdef0123456789abcdef01234567"
GENERATED_AT = "2027-01-01T00:00:00Z"


def parse_frontmatter(document: str) -> dict:
    """概念文書・index.md のフロントマターを辞書として取り出す。"""
    assert document.startswith("---\n")
    _, frontmatter, _ = document.split("---\n", 2)
    return yaml.safe_load(frontmatter)


def make_git_repo(src: Path) -> None:
    """最小構成の .git を持つスキャン対象を作る（gitバイナリ不要）。"""
    git_dir = src / ".git"
    (git_dir / "refs" / "heads").mkdir(parents=True)
    (git_dir / "config").write_text(
        '[remote "origin"]\n\turl = git@github.com:user/my-repo.git\n',
        encoding="utf-8",
    )
    (git_dir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (git_dir / "refs" / "heads" / "main").write_text(COMMIT + "\n", encoding="utf-8")


class TestConceptRelativePath:
    def test_appends_md_and_reproduces_structure(self):
        assert concept_relative_path(Path("src/main.py")) == Path("src/main.py.md")

    def test_markdown_source_gets_double_extension(self):
        assert concept_relative_path(Path("README.md")) == Path("README.md.md")

    def test_reserved_names_do_not_collide(self):
        assert concept_relative_path(Path("index.md")) == Path("index.md.md")
        assert concept_relative_path(Path("log.md")) == Path("log.md.md")
        assert concept_relative_path(Path("docs/index.md")) == Path("docs/index.md.md")


class TestOkfWriter:
    def test_concept_document_frontmatter(self, tmp_path):
        src = tmp_path / "src"
        (src / "sub").mkdir(parents=True)
        target = src / "sub" / "main.py"
        target.write_text('print("hi")\n', encoding="utf-8")

        document = OkfWriter(generated_at=GENERATED_AT).format_concept_document(
            src,
            target,
            repo_name="my-repo",
            project_key="PROJ",
            branch="main",
            commit=COMMIT,
            remote_url="git@github.com:user/my-repo.git",
            is_git_repo=True,
        )
        frontmatter = parse_frontmatter(document)
        assert frontmatter["type"] == "Source File"
        assert frontmatter["title"] == "sub/main.py"
        assert (
            frontmatter["resource"]
            == "https://github.com/user/my-repo/blob/main/sub/main.py"
        )
        assert frontmatter["sources"] == [
            {
                "id": "sub/main.py",
                "resource": "https://github.com/user/my-repo/blob/main/sub/main.py",
                "title": "sub/main.py",
            }
        ]
        assert frontmatter["generated"] == {
            "by": "process:g2m-export",
            "at": GENERATED_AT,
        }
        assert frontmatter["x-g2m-repository"] == "my-repo"
        assert frontmatter["x-g2m-project-key"] == "PROJ"
        assert frontmatter["x-g2m-branch"] == "main"
        assert frontmatter["x-g2m-commit"] == COMMIT
        assert frontmatter["x-g2m-path"] == "sub/main.py"
        # 根拠の無い項目は捏造しない
        for key in ("verified", "status", "stale_after", "superseded_by"):
            assert key not in frontmatter
        assert 'print("hi")' in document

    def test_concept_document_without_remote_omits_resource(self, tmp_path):
        src = tmp_path / "src"
        src.mkdir()
        target = src / "note.txt"
        target.write_text("hello\n", encoding="utf-8")

        document = OkfWriter(generated_at=GENERATED_AT).format_concept_document(
            src, target, repo_name="src"
        )
        frontmatter = parse_frontmatter(document)
        assert "resource" not in frontmatter
        assert "sources" not in frontmatter
        assert "x-g2m-repository" not in frontmatter
        assert "x-g2m-branch" not in frontmatter
        assert "x-g2m-commit" not in frontmatter
        assert frontmatter["x-g2m-path"] == "note.txt"

    def test_numeric_looking_strings_stay_strings(self, tmp_path):
        src = tmp_path / "src"
        src.mkdir()
        target = src / "123"
        target.write_text("hello\n", encoding="utf-8")

        document = OkfWriter(generated_at=GENERATED_AT).format_concept_document(
            src, target, repo_name="src", branch="1.0", is_git_repo=True
        )
        frontmatter = parse_frontmatter(document)
        assert frontmatter["title"] == "123"
        assert frontmatter["x-g2m-branch"] == "1.0"

    def test_body_fence_outgrows_content_backticks(self, tmp_path):
        src = tmp_path / "src"
        src.mkdir()
        target = src / "doc.md"
        target.write_text("```\ncode\n```\n", encoding="utf-8")

        document = OkfWriter(generated_at=GENERATED_AT).format_concept_document(
            src, target, repo_name="src"
        )
        assert "````md\n```\ncode\n```\n````" in document

    def test_write_bundle_index_and_concepts(self, tmp_path):
        src = tmp_path / "src"
        (src / "sub").mkdir(parents=True)
        files = []
        for rel in ("README.md", "index.md", "log.md", "my file.txt", "sub/a.py"):
            path = src / rel
            path.write_text(f"{rel}\n", encoding="utf-8")
            files.append(path)

        bundle = tmp_path / "bundle"
        writer = OkfWriter(generated_at=GENERATED_AT)
        written = writer.write(
            bundle,
            src,
            files,
            repo_name="my-repo",
            branch="main",
            commit=COMMIT,
            remote_url="https://github.com/user/my-repo",
            is_git_repo=True,
        )
        assert writer.exported_count == 5
        assert not writer.truncated
        assert written[0] == bundle / "index.md"
        for rel in (
            "README.md.md",
            "index.md.md",
            "log.md.md",
            "my file.txt.md",
            "sub/a.py.md",
        ):
            assert (bundle / rel).is_file()

        index = (bundle / "index.md").read_text(encoding="utf-8")
        frontmatter = parse_frontmatter(index)
        assert frontmatter["okf_version"] == "0.3"
        assert isinstance(frontmatter["okf_version"], str)
        assert frontmatter["x-g2m-commit"] == COMMIT
        # 空白を含むパスはURLエンコードしてリンクする
        assert "* [my file.txt](my%20file.txt.md)" in index
        assert "* [sub/a.py](sub/a.py.md)" in index

    def test_write_bundle_case_insensitive_collision(self, tmp_path):
        src = tmp_path / "src"
        src.mkdir()
        files = []
        for name in ("Foo.py", "foo.py"):
            path = src / name
            path.write_text(name + "\n", encoding="utf-8")
            files.append(path)
        if len(list(src.iterdir())) < 2:
            pytest.skip("大文字小文字を区別しないファイルシステム")

        bundle = tmp_path / "bundle"
        OkfWriter(generated_at=GENERATED_AT).write(bundle, src, files, repo_name="src")
        assert (bundle / "Foo.py.md").is_file()
        assert (bundle / "foo.py-2.md").is_file()

    def test_write_bundle_stop_threshold_truncates(self, tmp_path):
        src = tmp_path / "src"
        src.mkdir()
        files = []
        for name in ("a.txt", "b.txt", "c.txt"):
            path = src / name
            path.write_text("A" * 4096, encoding="utf-8")
            files.append(path)

        bundle = tmp_path / "bundle"
        # 1件目（約4KB）は入り、2件目で上限（約6KB）を超える設定
        writer = OkfWriter(stop_threshold_mb=0.006, generated_at=GENERATED_AT)
        writer.write(bundle, src, files, repo_name="src")
        assert writer.truncated
        assert writer.exported_count == 1
        index = (bundle / "index.md").read_text(encoding="utf-8")
        assert "[a.txt]" in index
        assert "[b.txt]" not in index


class TestGetCurrentCommit:
    def test_loose_ref(self, tmp_path):
        make_git_repo(tmp_path)
        assert get_current_commit(tmp_path) == COMMIT

    def test_packed_refs(self, tmp_path):
        git_dir = tmp_path / ".git"
        git_dir.mkdir()
        (git_dir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        (git_dir / "packed-refs").write_text(
            f"# pack-refs with: peeled fully-peeled sorted\n{COMMIT} refs/heads/main\n",
            encoding="utf-8",
        )
        assert get_current_commit(tmp_path) == COMMIT

    def test_detached_head(self, tmp_path):
        git_dir = tmp_path / ".git"
        git_dir.mkdir()
        (git_dir / "HEAD").write_text(COMMIT + "\n", encoding="utf-8")
        assert get_current_commit(tmp_path) == COMMIT

    def test_missing_returns_empty(self, tmp_path):
        assert get_current_commit(tmp_path) == ""
        git_dir = tmp_path / ".git"
        git_dir.mkdir()
        (git_dir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        assert get_current_commit(tmp_path) == ""


class TestCliOkf:
    def run_cli(self, args):
        with patch.object(sys, "argv", ["g2m_export.cli"] + args):
            main()

    def test_cli_okf_bundle(self, tmp_path):
        src = tmp_path / "src"
        src.mkdir()
        make_git_repo(src)
        (src / "main.py").write_text('print("hi")\n', encoding="utf-8")
        (src / "index.md").write_text("# top\n", encoding="utf-8")
        # バイナリは従来形式と同じく Scanner の判定で除外される
        (src / "bin.dat").write_bytes(b"\x00\x01")

        output_dir = tmp_path / "output"
        self.run_cli(
            [
                str(src),
                "--output-dir",
                str(output_dir),
                "--output-format",
                "okf",
                "--overwrite",
            ]
        )
        bundle = output_dir / "【Repo】 my-repo_okf"
        assert (bundle / "index.md").is_file()
        assert (bundle / "main.py.md").is_file()
        assert (bundle / "index.md.md").is_file()
        assert not (bundle / "bin.dat.md").exists()
        concept = (bundle / "main.py.md").read_text(encoding="utf-8")
        frontmatter = parse_frontmatter(concept)
        assert frontmatter["x-g2m-commit"] == COMMIT
        assert frontmatter["resource"].endswith("/blob/main/main.py")

    def test_cli_okf_from_config(self, tmp_path):
        src = tmp_path / "src"
        src.mkdir()
        (src / "a.txt").write_text("hello\n", encoding="utf-8")
        (src / "g2m_config.yaml").write_text(
            'output_format: "okf"\noverwrite: true\n', encoding="utf-8"
        )
        output_dir = tmp_path / "output"
        self.run_cli([str(src), "--output-dir", str(output_dir)])
        assert (output_dir / "【Dir】 src_okf" / "index.md").is_file()

    def test_cli_okf_explicit_output_existing_without_overwrite(self, tmp_path):
        src = tmp_path / "src"
        src.mkdir()
        (src / "a.txt").write_text("hello\n", encoding="utf-8")
        output_dir = tmp_path / "output"
        (output_dir / "bundle").mkdir(parents=True)
        with pytest.raises(SystemExit):
            self.run_cli(
                [
                    str(src),
                    "--output-dir",
                    str(output_dir),
                    "--output-format",
                    "okf",
                    "--output",
                    "bundle.md",
                    "--no-overwrite",
                ]
            )

    def test_cli_default_markdown_has_no_frontmatter(self, tmp_path):
        src = tmp_path / "src"
        src.mkdir()
        (src / "a.txt").write_text("hello\n", encoding="utf-8")
        output_dir = tmp_path / "output"
        self.run_cli([str(src), "--output-dir", str(output_dir), "--overwrite"])
        out_files = list(output_dir.glob("*.md"))
        assert len(out_files) == 1
        assert not out_files[0].read_text(encoding="utf-8").startswith("---\n")

    def test_resolve_output_format(self):
        assert resolve_output_format({}, None) == "markdown"
        assert resolve_output_format({"output_format": " OKF "}, None) == "okf"
        assert resolve_output_format({"output_format": "okf"}, "markdown") == (
            "markdown"
        )
        with pytest.raises(SystemExit):
            resolve_output_format({"output_format": "yaml"}, None)


class TestHeyDeerFindings:
    """PR #16 のレビュー指摘に対する回帰テスト。"""

    def run_cli(self, args):
        with patch.object(sys, "argv", ["g2m_export.cli"] + args):
            main()

    def test_extensionless_reserved_names(self):
        assert concept_relative_path(Path("index")) == Path("index.md.md")
        assert concept_relative_path(Path("log")) == Path("log.md.md")
        assert concept_relative_path(Path("docs/index")) == Path("docs/index.md.md")

    def test_extensionless_index_bundle(self, tmp_path):
        src = tmp_path / "src"
        src.mkdir()
        (src / "index").write_text("top\n", encoding="utf-8")
        bundle = tmp_path / "bundle"
        OkfWriter(generated_at=GENERATED_AT).write(
            bundle, src, [src / "index"], repo_name="src"
        )
        assert (bundle / "index.md.md").is_file()
        index = (bundle / "index.md").read_text(encoding="utf-8")
        assert "* [index](index.md.md)" in index

    def test_numbered_candidate_does_not_overwrite(self, tmp_path):
        src = tmp_path / "src"
        src.mkdir()
        files = []
        for name in ("Foo.py", "foo.py", "foo.py-2"):
            path = src / name
            path.write_text(name + "\n", encoding="utf-8")
            files.append(path)
        if len(list(src.iterdir())) < 3:
            pytest.skip("大文字小文字を区別しないファイルシステム")
        bundle = tmp_path / "bundle"
        writer = OkfWriter(generated_at=GENERATED_AT)
        written = writer.write(bundle, src, files, repo_name="src")
        concepts = written[1:]
        assert len({str(p).casefold() for p in concepts}) == 3
        bodies = {p.read_text(encoding="utf-8") for p in concepts}
        assert any("Foo.py\n" in b for b in bodies)
        assert any("foo.py\n" in b for b in bodies)
        assert any("foo.py-2\n" in b for b in bodies)

    def test_concept_name_vs_directory_collision(self, tmp_path):
        src = tmp_path / "src"
        (src / "foo.md").mkdir(parents=True)
        (src / "foo").write_text("foo\n", encoding="utf-8")
        (src / "foo.md" / "bar.py").write_text("bar\n", encoding="utf-8")
        bundle = tmp_path / "bundle"
        OkfWriter(generated_at=GENERATED_AT).write(
            bundle,
            src,
            [src / "foo", src / "foo.md" / "bar.py"],
            repo_name="src",
        )
        assert (bundle / "foo-2.md").is_file()
        assert (bundle / "foo.md" / "bar.py.md").is_file()

    def test_bundle_dir_must_not_be_src_dir(self, tmp_path):
        src = tmp_path / "src"
        src.mkdir()
        (src / "index.md").write_text("# original\n", encoding="utf-8")
        with pytest.raises(ValueError, match="束ルート"):
            OkfWriter(generated_at=GENERATED_AT).write(
                src, src, [src / "index.md"], repo_name="src"
            )
        assert (src / "index.md").read_text(encoding="utf-8") == "# original\n"

    def test_cli_bundle_dir_must_not_be_src_dir(self, tmp_path):
        src = tmp_path / "src"
        src.mkdir()
        (src / "index.md").write_text("# original\n", encoding="utf-8")
        with pytest.raises(SystemExit):
            self.run_cli(
                [
                    str(src),
                    "--output-dir",
                    str(tmp_path),
                    "--output-format",
                    "okf",
                    "--output",
                    "src",
                    "--overwrite",
                ]
            )
        assert (src / "index.md").read_text(encoding="utf-8") == "# original\n"

    def test_cli_bundle_over_source_index_refused(self, tmp_path):
        src = tmp_path / "src"
        (src / "sub").mkdir(parents=True)
        (src / "sub" / "index.md").write_text("# original\n", encoding="utf-8")
        (src / "a.txt").write_text("hello\n", encoding="utf-8")
        with pytest.raises(SystemExit):
            self.run_cli(
                [
                    str(src),
                    "--output-dir",
                    str(src),
                    "--output-format",
                    "okf",
                    "--output",
                    "sub",
                    "--overwrite",
                ]
            )
        assert (src / "sub" / "index.md").read_text(encoding="utf-8") == (
            "# original\n"
        )

    def test_cli_previous_bundle_not_reingested(self, tmp_path, monkeypatch):
        src = tmp_path / "src"
        src.mkdir()
        (src / "a.txt").write_text("hello\n", encoding="utf-8")
        monkeypatch.chdir(src)
        # 既定の出力先 output/ はスキャン対象配下。2回実行しても増えない
        self.run_cli([str(src), "--output-format", "okf", "--overwrite"])
        self.run_cli([str(src), "--output-format", "okf", "--overwrite"])
        bundle = src / "output" / "【Dir】 src_okf"
        concepts = sorted(
            p.relative_to(bundle).as_posix() for p in bundle.rglob("*") if p.is_file()
        )
        assert concepts == ["a.txt.md", "index.md"]

    def test_cli_timestamp_bundles_not_reingested(self, tmp_path, monkeypatch):
        src = tmp_path / "src"
        src.mkdir()
        (src / "a.txt").write_text("hello\n", encoding="utf-8")
        monkeypatch.chdir(src)
        self.run_cli([str(src), "--output-format", "okf"])
        self.run_cli([str(src), "--output-format", "okf"])
        bundles = sorted((src / "output").iterdir())
        assert len(bundles) == 2
        for bundle in bundles:
            concepts = sorted(
                p.relative_to(bundle).as_posix()
                for p in bundle.rglob("*")
                if p.is_file()
            )
            assert concepts == ["a.txt.md", "index.md"]

    def test_subdirectory_remote_url_prefix(self, tmp_path):
        repo = tmp_path / "repo"
        (repo / "src").mkdir(parents=True)
        make_git_repo(repo)
        (repo / "src" / "main.py").write_text("print(1)\n", encoding="utf-8")
        output_dir = tmp_path / "output"
        self.run_cli(
            [
                str(repo / "src"),
                "--output-dir",
                str(output_dir),
                "--output-format",
                "okf",
                "--overwrite",
            ]
        )
        concept = (output_dir / "【Repo】 my-repo_okf" / "main.py.md").read_text(
            encoding="utf-8"
        )
        frontmatter = parse_frontmatter(concept)
        # title / x-g2m-path はスキャン対象基準、resource はGitルート基準
        assert frontmatter["title"] == "main.py"
        assert frontmatter["x-g2m-path"] == "main.py"
        assert frontmatter["resource"].endswith("/blob/main/src/main.py")

    def test_remote_url_encoding_and_credentials(self, tmp_path):
        from g2m_export.git_utils import get_file_remote_url, sanitize_remote_url

        assert (
            sanitize_remote_url("https://user:secret@github.com/user/repo.git")
            == "https://github.com/user/repo"
        )
        assert (
            sanitize_remote_url("ssh://git@github.com/user/repo.git")
            == "https://github.com/user/repo"
        )
        url = get_file_remote_url(
            "https://user:secret@github.com/user/repo", "main", "docs/a#b c.md"
        )
        assert url == "https://github.com/user/repo/blob/main/docs/a%23b%20c.md"
        assert "secret" not in url

    def test_written_bytes_use_lf(self, tmp_path):
        src = tmp_path / "src"
        src.mkdir()
        (src / "a.txt").write_text("one\ntwo\n", encoding="utf-8")
        bundle = tmp_path / "bundle"
        OkfWriter(generated_at=GENERATED_AT).write(
            bundle, src, [src / "a.txt"], repo_name="src"
        )
        assert b"\r\n" not in (bundle / "a.txt.md").read_bytes()
        assert b"\r\n" not in (bundle / "index.md").read_bytes()

    def test_symlink_to_outside_does_not_crash(self, tmp_path):
        src = tmp_path / "src"
        src.mkdir()
        outside = tmp_path / "LICENSE"
        outside.write_text("license\n", encoding="utf-8")
        try:
            (src / "LICENSE").symlink_to(outside)
        except OSError:
            pytest.skip("シンボリックリンクを作成できない環境")
        output_dir = tmp_path / "output"
        self.run_cli(
            [
                str(src),
                "--output-dir",
                str(output_dir),
                "--output-format",
                "okf",
                "--overwrite",
            ]
        )
        assert (output_dir / "【Dir】 src_okf" / "LICENSE.md").is_file()

    def test_http_origin_scheme_preserved(self):
        from g2m_export.git_utils import sanitize_remote_url

        assert (
            sanitize_remote_url("http://git.example.org:8080/team/repo.git")
            == "http://git.example.org:8080/team/repo"
        )
        assert (
            sanitize_remote_url("http://user:secret@git.example.org/team/repo.git")
            == "http://git.example.org/team/repo"
        )

    def test_quoted_origin_credentials_removed(self, tmp_path):
        from g2m_export.git_utils import get_remote_url, sanitize_remote_url

        git_dir = tmp_path / ".git"
        git_dir.mkdir()
        (git_dir / "config").write_text(
            '[remote "origin"]\n'
            '\turl = "https://user:secret@github.com/user/repo.git"\n',
            encoding="utf-8",
        )
        url = get_remote_url(tmp_path)
        assert sanitize_remote_url(url) == "https://github.com/user/repo"
        # 引用符付きのまま渡されても除去できる
        assert (
            sanitize_remote_url('"https://user:secret@github.com/user/repo.git"')
            == "https://github.com/user/repo"
        )
        # 解釈できない形式は出典URLを出さない
        assert sanitize_remote_url("unknown://user:secret@host/repo") == ""
        from g2m_export.git_utils import get_file_remote_url

        assert get_file_remote_url("unknown://host/repo", "main", "a.py") == ""

    def test_bundle_named_source_dir_not_excluded_without_marker(
        self, tmp_path, monkeypatch
    ):
        # 生成名パターンに一致するだけの通常ソースは除外しない
        src = tmp_path / "src"
        past_like = src / "output" / "【Dir】 src_okf_260101_000000"
        past_like.mkdir(parents=True)
        (past_like / "note.txt").write_text("keep me\n", encoding="utf-8")
        (src / "a.txt").write_text("hello\n", encoding="utf-8")
        monkeypatch.chdir(src)
        self.run_cli([str(src), "--output-format", "okf", "--overwrite"])
        bundle = src / "output" / "【Dir】 src_okf"
        concept = bundle / "output" / "【Dir】 src_okf_260101_000000" / "note.txt.md"
        assert concept.is_file()
        assert "keep me" in concept.read_text(encoding="utf-8")

    def test_cli_bundle_over_nonempty_source_dir_refused(self, tmp_path):
        # index.md が無くても、既存非空ディレクトリ内のソースを上書きしない
        src = tmp_path / "src"
        (src / "sub").mkdir(parents=True)
        (src / "sub" / "a.txt.md").write_text("# original\n", encoding="utf-8")
        (src / "a.txt").write_text("hello\n", encoding="utf-8")
        with pytest.raises(SystemExit):
            self.run_cli(
                [
                    str(src),
                    "--output-dir",
                    str(src),
                    "--output-format",
                    "okf",
                    "--output",
                    "sub",
                    "--overwrite",
                ]
            )
        assert (src / "sub" / "a.txt.md").read_text(encoding="utf-8") == (
            "# original\n"
        )
        assert not (src / "sub" / "index.md").exists()

    def test_invalid_remote_url_omitted_not_crash(self):
        from g2m_export.git_utils import get_file_remote_url, sanitize_remote_url

        # 不正ポート・閉じていない角括弧でも例外にせず出典URLを省略する
        assert sanitize_remote_url("https://github.com:99999/user/repo.git") == ""
        assert sanitize_remote_url("https://[::1/user/repo.git") == ""
        assert (
            get_file_remote_url("https://github.com:99999/user/repo", "main", "a.py")
            == ""
        )

    def test_ipv6_remote_url_keeps_brackets(self):
        from g2m_export.git_utils import sanitize_remote_url

        assert (
            sanitize_remote_url("https://user:secret@[2001:db8::1]:8080/team/repo.git")
            == "https://[2001:db8::1]:8080/team/repo"
        )

    def test_reserved_name_directory_bundle(self, tmp_path):
        # 先頭ディレクトリが index.md / log.md でも束ルートと衝突しない
        assert concept_relative_path(Path("index.md/a.txt")) == Path(
            "index.md-2/a.txt.md"
        )
        assert concept_relative_path(Path("log.md/b.txt")) == Path("log.md-2/b.txt.md")
        src = tmp_path / "src"
        (src / "index.md").mkdir(parents=True)
        (src / "index.md" / "a.txt").write_text("hello\n", encoding="utf-8")
        bundle = tmp_path / "bundle"
        OkfWriter(generated_at=GENERATED_AT).write(
            bundle, src, [src / "index.md" / "a.txt"], repo_name="src"
        )
        assert (bundle / "index.md").is_file()
        assert (bundle / "index.md-2" / "a.txt.md").is_file()
        index = (bundle / "index.md").read_text(encoding="utf-8")
        assert "index.md-2/a.txt.md" in index

    def test_interrupted_bundle_has_marker_and_not_reingested(
        self, tmp_path, monkeypatch
    ):
        # 概念文書の書き込みで中断しても index.md マーカーが先に残る
        src = tmp_path / "src"
        src.mkdir()
        (src / "a.txt").write_text("hello\n", encoding="utf-8")
        bundle = tmp_path / "bundle"
        original_write = OkfWriter._write_text

        def fail_on_concept(path, content):
            if path.name == "a.txt.md":
                raise SystemExit(1)
            return original_write(path, content)

        with (
            patch.object(OkfWriter, "_write_text", staticmethod(fail_on_concept)),
            pytest.raises(SystemExit),
        ):
            OkfWriter(generated_at=GENERATED_AT).write(
                bundle, src, [src / "a.txt"], repo_name="src"
            )
        marker = (bundle / "index.md").read_text(encoding="utf-8")
        assert "okf_version:" in marker and "x-g2m-" in marker

        # 中断したバンドルがスキャン対象内にあっても再収録されない
        src2 = tmp_path / "src2"
        interrupted = src2 / "output" / "【Dir】 src2_okf_260101_000000"
        interrupted.mkdir(parents=True)
        (interrupted / "index.md").write_text(marker, encoding="utf-8")
        (interrupted / "a.txt.md").write_text("# concept\n", encoding="utf-8")
        (src2 / "a.txt").write_text("hello\n", encoding="utf-8")
        monkeypatch.chdir(src2)
        self.run_cli([str(src2), "--output-format", "okf", "--overwrite"])
        new_bundle = src2 / "output" / "【Dir】 src2_okf"
        concepts = sorted(
            p.relative_to(new_bundle).as_posix()
            for p in new_bundle.rglob("*")
            if p.is_file()
        )
        assert concepts == ["a.txt.md", "index.md"]

    def test_overwrite_interrupt_keeps_previous_index(self, tmp_path):
        # 上書き更新が中断しても前回の索引リンクを失わない
        src = tmp_path / "src"
        src.mkdir()
        (src / "a.txt").write_text("hello\n", encoding="utf-8")
        bundle = tmp_path / "bundle"
        writer = OkfWriter(generated_at=GENERATED_AT)
        writer.write(bundle, src, [src / "a.txt"], repo_name="src")
        previous_index = (bundle / "index.md").read_text(encoding="utf-8")
        assert "a.txt.md" in previous_index

        original_write = OkfWriter._write_text

        def fail_on_concept(path, content):
            if path.name == "a.txt.md":
                raise SystemExit(1)
            return original_write(path, content)

        with (
            patch.object(OkfWriter, "_write_text", staticmethod(fail_on_concept)),
            pytest.raises(SystemExit),
        ):
            writer.write(bundle, src, [src / "a.txt"], repo_name="src")
        assert (bundle / "index.md").read_text(encoding="utf-8") == previous_index
