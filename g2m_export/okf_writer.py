"""OKF v0.3 バンドル生成・出力モジュール。

既定の1ファイル統合Markdown形式（markdown_writer.py）とは別に、ソース
ファイルごとに1ファイルの概念文書と束ルート index.md からなる
Open Knowledge Format (OKF) v0.3 バンドルを書き出す。
項目ごとの対応は docs/okf-mapping.md を参照。
"""

from __future__ import annotations

import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

import yaml

from .git_utils import get_file_remote_url

# YAML 1.2 コアスキーマで文字列以外（null / bool / int / float）に解決される表記。
# PyYAML（YAML 1.1系の型判定）では引用符なしで出るもの（例: "08", "1e3", "0o17"）が
# あるため、OKFのYAML 1.2読取側で型が変わらないよう明示的に引用する。
# okf_version の "0.3" や、数値に見えるブランチ名・パスが対象になる。
_YAML12_NON_STRING_RE = re.compile(
    r"^(?:"
    r"~|null|Null|NULL"
    r"|true|True|TRUE|false|False|FALSE"
    r"|[-+]?[0-9]+"
    r"|0o[0-7]+"
    r"|0x[0-9a-fA-F]+"
    r"|[-+]?(?:[0-9]+\.[0-9]*|\.[0-9]+|[0-9]+)(?:[eE][-+]?[0-9]+)"
    r"|[-+]?(?:[0-9]+\.[0-9]*|\.[0-9]+)"
    r"|[-+]?\.(?:inf|Inf|INF)"
    r"|\.(?:nan|NaN|NAN)"
    r")$"
)


class _OkfYamlDumper(yaml.SafeDumper):
    """フロントマター用YAMLダンパー。文字列の型がYAML 1.2でも保たれるようにする。"""


def _represent_str(dumper: yaml.SafeDumper, data: str) -> yaml.Node:
    """文字列を表現する。YAML 1.2で数値等になる表記には引用符を付ける。"""
    style = "'" if _YAML12_NON_STRING_RE.match(data) else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", data, style=style)


_OkfYamlDumper.add_representer(str, _represent_str)


def concept_relative_path(relative_path: Path) -> Path:
    """ソースファイルの相対パスから概念文書の相対パスを決める。

    ディレクトリ構造はそのまま再現し、ファイル名の末尾に ``.md`` を付ける
    （例: ``src/main.py`` -> ``src/main.py.md``、``README.md`` ->
    ``README.md.md``）。全ファイルに一律に付けることで対応が一対一になり、
    OKFの予約名 ``index.md`` / ``log.md`` とも衝突しない
    （``index.md`` -> ``index.md.md``）。拡張子なしの ``index`` / ``log`` は
    そのままだと予約名になるため、もう1つ ``.md`` を付ける
    （``index`` -> ``index.md.md``）。先頭ディレクトリ自体が予約名
    （``index.md/`` など）の場合は、束ルートの ``index.md`` ファイルと
    衝突するため代替名にする（``index.md/a.txt`` ->
    ``index.md-2/a.txt.md``）。
    """
    concept_name = relative_path.name + ".md"
    if concept_name.casefold() in ("index.md", "log.md"):
        concept_name += ".md"
    parts = list(relative_path.parts)
    if len(parts) > 1 and parts[0].casefold() in ("index.md", "log.md"):
        parts[0] = f"{parts[0]}-2"
        return Path(*parts[:-1], concept_name)
    return relative_path.with_name(concept_name)


def _remote_relative_path(relative_posix: str, remote_path_prefix: str) -> str:
    """リモートURL用の相対パスを作る。Gitルート基準の接頭辞があれば付ける。"""
    prefix = remote_path_prefix.strip("/")
    return f"{prefix}/{relative_posix}" if prefix else relative_posix


def _is_relative_to(path: Path, other: Path) -> bool:
    """path が other の配下にあるか判定する。"""
    try:
        path.relative_to(other)
    except ValueError:
        return False
    return True


class OkfWriter:
    """ソースファイル群を OKF v0.3 バンドルとして書き出すクラス。

    バンドルは呼び出し側が決めたディレクトリ（束ルート）に作り、直下に
    ``index.md``、配下に相対パス構造を再現した概念文書を置く。
    バイナリ判定や除外は Scanner 側で済んでいる前提で、渡された
    ファイルだけを概念文書化する（従来形式と同じ対象範囲）。
    """

    def __init__(
        self,
        stop_threshold_mb: float | None = None,
        generated_at: str | None = None,
    ) -> None:
        """OkfWriterを初期化する。

        Args:
            stop_threshold_mb: 概念文書の累計出力上限（MB）。
                超える見込みになった時点で次のファイルから打ち切る
            generated_at: generated.at に書く RFC 3339 日時
                （省略時は現在時刻UTC）
        """
        self._stop_threshold_mb = stop_threshold_mb
        self._generated_at = generated_at
        # 直近の write() で実際に収録したファイル数と打ち切り有無
        self.exported_count = 0
        self.truncated = False

    def write(
        self,
        bundle_dir: Path,
        src_dir: Path,
        files: list[Path],
        repo_name: str,
        project_key: str = "",
        branch: str = "",
        commit: str = "",
        remote_url: str = "",
        is_git_repo: bool = False,
        remote_path_prefix: str = "",
    ) -> list[Path]:
        """ソースファイル群を OKF v0.3 バンドルとして出力する。

        Args:
            bundle_dir: 束ルートになる出力ディレクトリ
            src_dir: スキャン対象ディレクトリ（相対パスの基準）
            files: 概念文書化するファイル（Scanner の判定通過済み）
            repo_name: リポジトリ名またはディレクトリ名
            project_key: プロジェクトキー（取得できた場合のみ）
            branch: カレントブランチ名（取得できた場合のみ）
            commit: HEADのコミットハッシュ（取得できた場合のみ）
            remote_url: リモートURL（ファイル単位URLの生成に使用）
            is_git_repo: Gitリポジトリかどうか（x-g2m-repository の要否）
            remote_path_prefix: Gitルートからスキャン対象までの相対パス。
                リモートURLの生成にだけ使い、title等はスキャン対象基準のまま

        Returns:
            出力されたファイルパスのリスト（index.md が先頭）
        """
        # 束ルートがスキャン対象自身やその親だと、元の index.md などを
        # 上書きしてソースを壊すため拒否する
        bundle_resolved = bundle_dir.resolve()
        src_resolved = src_dir.resolve()
        if bundle_resolved == src_resolved or _is_relative_to(
            src_resolved, bundle_resolved
        ):
            raise ValueError(
                "束ルートにスキャン対象自身やその親ディレクトリは指定できません"
            )
        self.exported_count = 0
        self.truncated = False
        generated_at = self._generated_at or self._now_rfc3339()
        self._ensure_dir(bundle_dir)
        # 概念文書より先に index.md（生成マーカー）を書く。途中で中断しても
        # 生成済みバンドルとして判定でき、再実行時に概念文書がソースとして
        # 再収録されたり、上書き再出力が拒否されたりしない。リンク一覧は
        # 全件処理後に最終版で上書きする。既に生成済み索引がある場合は
        # それ自体がマーカーになるため、上書き更新の中断で前回の索引を
        # 失わないよう最終版ができるまで保持する
        if not self._has_generated_index(bundle_dir):
            self._write_text(
                bundle_dir / "index.md",
                self._index_document(
                    repo_name, [], project_key, branch, commit, is_git_repo
                ),
            )

        stop_bytes = (
            self._stop_threshold_mb * 1024 * 1024
            if self._stop_threshold_mb is not None
            else None
        )
        total_bytes_written = 0
        entries: list[tuple[Path, Path]] = []  # (概念文書の相対パス, 元の相対パス)
        seen: set[str] = set()
        # 概念文書の配置に必要なディレクトリを先に確保し、概念文書名が
        # ディレクトリ名と衝突しないようにする（例: 元の foo と foo.md/bar.py）
        reserved_dirs: set[str] = set()
        for file_path in files:
            concept = concept_relative_path(file_path.relative_to(src_dir))
            for parent in concept.parents:
                if parent != Path("."):
                    reserved_dirs.add(parent.as_posix().casefold())

        for file_path in sorted(files):
            relative_path = file_path.relative_to(src_dir)
            concept_path = self._unique_concept_path(relative_path, seen, reserved_dirs)
            document = self.format_concept_document(
                src_dir,
                file_path,
                repo_name=repo_name,
                project_key=project_key,
                branch=branch,
                commit=commit,
                remote_url=remote_url,
                is_git_repo=is_git_repo,
                generated_at=generated_at,
                remote_path_prefix=remote_path_prefix,
            )
            document_bytes = len(document.encode("utf-8"))
            # 全体制限のチェック（従来形式と同じく、超える見込みで打ち切る。
            # ただし1件も出せない事態を避けるため、最初の1件は常に出力する）
            if (
                stop_bytes is not None
                and entries
                and total_bytes_written + document_bytes > stop_bytes
            ):
                self.truncated = True
                break
            self._write_text(bundle_dir / concept_path, document)
            total_bytes_written += document_bytes
            entries.append((concept_path, relative_path))
            self.exported_count += 1

        index_path = bundle_dir / "index.md"
        self._write_text(
            index_path,
            self._index_document(
                repo_name, entries, project_key, branch, commit, is_git_repo
            ),
        )
        return [index_path] + [bundle_dir / concept for concept, _ in entries]

    def format_concept_document(
        self,
        src_dir: Path,
        file_path: Path,
        repo_name: str = "",
        project_key: str = "",
        branch: str = "",
        commit: str = "",
        remote_url: str = "",
        is_git_repo: bool = False,
        generated_at: str | None = None,
        remote_path_prefix: str = "",
    ) -> str:
        """単一ソースファイルの OKF 概念文書（フロントマター＋本文）を生成する。"""
        at = generated_at or self._generated_at or self._now_rfc3339()
        relative_path = file_path.relative_to(src_dir)
        frontmatter = self._frontmatter(
            relative_path,
            repo_name=repo_name,
            project_key=project_key,
            branch=branch,
            commit=commit,
            remote_url=remote_url,
            is_git_repo=is_git_repo,
            generated_at=at,
            remote_path_prefix=remote_path_prefix,
        )
        body = self._body(
            file_path, relative_path, remote_url, branch, remote_path_prefix
        )
        return self._dump_frontmatter(frontmatter) + "\n" + body

    def _frontmatter(
        self,
        relative_path: Path,
        repo_name: str,
        project_key: str,
        branch: str,
        commit: str,
        remote_url: str,
        is_git_repo: bool,
        generated_at: str,
        remote_path_prefix: str = "",
    ) -> dict[str, Any]:
        """概念文書のフロントマター辞書を構築する。空の任意項目は省略する。"""
        rel_posix = relative_path.as_posix()
        file_remote_url = get_file_remote_url(
            remote_url, branch, _remote_relative_path(rel_posix, remote_path_prefix)
        )

        frontmatter: dict[str, Any] = {"type": "Source File", "title": rel_posix}
        if file_remote_url:
            frontmatter["resource"] = file_remote_url
            # sources は取得できた範囲で書く。ローカルのファイル更新時刻は
            # 元ファイルの最終更新とは限らないため last_modified は書かない。
            frontmatter["sources"] = [
                {"id": rel_posix, "resource": file_remote_url, "title": rel_posix}
            ]
        frontmatter["generated"] = {"by": "process:g2m-export", "at": generated_at}

        # x-g2m-* 拡張キー。verified / status / stale_after は根拠が無いため
        # 捏造せず書かない（docs/okf-mapping.md 参照）。
        if is_git_repo and repo_name:
            frontmatter["x-g2m-repository"] = repo_name
        if project_key:
            frontmatter["x-g2m-project-key"] = project_key
        if branch:
            frontmatter["x-g2m-branch"] = branch
        if commit:
            frontmatter["x-g2m-commit"] = commit
        frontmatter["x-g2m-path"] = rel_posix
        return frontmatter

    def _body(
        self,
        file_path: Path,
        relative_path: Path,
        remote_url: str,
        branch: str,
        remote_path_prefix: str = "",
    ) -> str:
        """概念文書の本文を生成する。従来形式のファイルセクションに準じる。"""
        rel_posix = relative_path.as_posix()
        lines = [f"# {rel_posix}", ""]
        file_remote_url = get_file_remote_url(
            remote_url, branch, _remote_relative_path(rel_posix, remote_path_prefix)
        )
        if file_remote_url:
            lines.append(f"Source URL: [View on Remote]({file_remote_url})")
            lines.append("")
        try:
            # UTF-8 での読み込みを試みる。Scanner でのチェックを通過している前提
            content = file_path.read_text(encoding="utf-8", errors="ignore")
        except OSError as e:
            content = (
                "ファイルの読み込みに失敗しました（現象）。"
                "ファイルが途中で削除されたか、権限がない可能性があります"
                f"（対処方法）。詳細: {e}（原因）"
            )
        # 本文中のバッククォート列でフェンスが閉じないよう長さを調整する
        longest_run = max((len(run) for run in re.findall(r"`+", content)), default=0)
        fence = "`" * max(3, longest_run + 1)
        language = relative_path.suffix.lstrip(".")
        if not re.fullmatch(r"[A-Za-z0-9+#-]*", language):
            language = ""
        lines.append(f"{fence}{language}")
        # join が改行を1つ足すため、末尾の改行は1つだけ取り除いて二重空行を避ける
        lines.append(content.removesuffix("\n"))
        lines.append(fence)
        return "\n".join(lines) + "\n"

    def _index_document(
        self,
        repo_name: str,
        entries: list[tuple[Path, Path]],
        project_key: str,
        branch: str,
        commit: str,
        is_git_repo: bool,
    ) -> str:
        """束ルート index.md（バンドルメタデータ＋相対リンク一覧）を生成する。"""
        frontmatter: dict[str, Any] = {
            "okf_version": "0.3",
            "title": repo_name,
            "description": (
                f"{repo_name} のソースファイル {len(entries)} 件を収録した"
                " OKF v0.3 バンドル。"
            ),
            # 生成済みバンドルの判定（再収録防止）にも使うため常時書く
            "x-g2m-tool": "g2m-export",
        }
        if is_git_repo and repo_name:
            frontmatter["x-g2m-repository"] = repo_name
        if project_key:
            frontmatter["x-g2m-project-key"] = project_key
        if branch:
            frontmatter["x-g2m-branch"] = branch
        if commit:
            frontmatter["x-g2m-commit"] = commit

        lines = [f"# {repo_name}", ""]
        for concept_path, relative_path in entries:
            label = (
                relative_path.as_posix()
                .replace("\\", "\\\\")
                .replace("[", "\\[")
                .replace("]", "\\]")
            )
            # 空白や日本語を含むパスでもリンクが壊れないようURLエンコードする
            href = quote(concept_path.as_posix())
            lines.append(f"* [{label}]({href})")
        return self._dump_frontmatter(frontmatter) + "\n" + "\n".join(lines) + "\n"

    @staticmethod
    def _unique_concept_path(
        relative_path: Path, seen: set[str], reserved_dirs: set[str]
    ) -> Path:
        """概念文書の相対パスを決める。

        大文字小文字だけ違う衝突、連番候補との衝突、再現するディレクトリ名
        との衝突を避け、最終的に割り当てたパスをすべて記録する。
        """
        concept_path = concept_relative_path(relative_path)
        counter = 1
        while True:
            key = concept_path.as_posix().casefold()
            if key not in seen and key not in reserved_dirs:
                seen.add(key)
                return concept_path
            counter += 1
            concept_path = concept_path.with_name(f"{relative_path.name}-{counter}.md")

    @staticmethod
    def _has_generated_index(bundle_dir: Path) -> bool:
        """束ルートに生成済みバンドルの index.md（マーカー）があるか判定する。"""
        index_path = bundle_dir / "index.md"
        if not index_path.is_file():
            return False
        try:
            head = index_path.read_text(encoding="utf-8", errors="ignore")[:4096]
        except OSError:
            return False
        if not head.startswith("---\n"):
            return False
        frontmatter = head[4:].split("\n---", 1)[0]
        return "okf_version:" in frontmatter and "x-g2m-" in frontmatter

    @staticmethod
    def _dump_frontmatter(frontmatter: dict[str, Any]) -> str:
        """フロントマター辞書を YAML ブロック文字列にする。"""
        dumped = yaml.dump(
            frontmatter,
            Dumper=_OkfYamlDumper,
            allow_unicode=True,
            sort_keys=False,
            default_flow_style=False,
            width=1000000,
        )
        return f"---\n{dumped}---\n"

    @staticmethod
    def _now_rfc3339() -> str:
        """現在時刻を RFC 3339（UTC、秒精度）で返す。"""
        # datetime.UTC は Python 3.11 以降のため timezone.utc を使う
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: UP017

    @staticmethod
    def _ensure_dir(path: Path) -> None:
        """ディレクトリを作成する。失敗時は従来形式と同じ形式でエラー終了する。"""
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            print(
                "出力先ディレクトリの作成に失敗しました（現象）。"
                f"権限を確認してください（対処方法）。詳細: {e}（原因）",
                file=sys.stderr,
            )
            raise SystemExit(1) from e

    @staticmethod
    def _write_text(file_path: Path, content: str) -> None:
        """コンテンツをファイルに書き出す。失敗時はエラー終了する。"""
        try:
            file_path.parent.mkdir(parents=True, exist_ok=True)
            # 改行変換（WindowsのCRLF化）で実サイズが判定とずれないよう
            # UTF-8バイト列のまま書き出す
            file_path.write_bytes(content.encode("utf-8"))
        except OSError as e:
            print(
                "ファイルの書き出しに失敗しました（現象）。"
                "出力先ディレクトリの権限やディスク容量を確認してください"
                f"（対処方法）。詳細: {e}（原因）",
                file=sys.stderr,
            )
            raise SystemExit(1) from e
