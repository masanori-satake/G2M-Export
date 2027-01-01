from __future__ import annotations

import argparse
import re
import sys
from datetime import datetime
from pathlib import Path

import yaml

from .git_utils import (
    get_current_branch,
    get_current_commit,
    get_git_root,
    get_remote_url,
    parse_repo_info,
)
from .markdown_writer import (
    generate_file_section,
    generate_header,
    write_to_file,
)
from .okf_writer import OkfWriter
from .scanner import scan_files

# 有効な出力形式（markdown: 従来の1ファイル統合形式、okf: OKF v0.3 バンドル形式）
_VALID_OUTPUT_FORMATS = {"markdown", "okf"}


def load_config(config_path: Path) -> dict:
    """指定されたパスからYAML形式の設定ファイルを読み込む。

    ファイルが存在しない、または内容が空の場合は空の辞書を返す。
    読み込みに失敗した場合は、エラーメッセージを表示し空の辞書を返す。
    """
    if config_path.exists():
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                config = yaml.safe_load(f)
                return config if config is not None else {}
        except yaml.YAMLError as e:
            print(
                f"設定ファイルの解析に失敗しました（現象）。{config_path} の内容が正しいYAML形式か確認してください（対処方法）。詳細: {e}（原因）"
            )
            return {}
        except OSError as e:
            print(
                f"設定ファイルの読み込みに失敗しました（現象）。{config_path} のアクセス権限などを確認してください（対処方法）。詳細: {e}（原因）"
            )
            return {}
    return {}


def resolve_output_format(config: dict, cli_value: str | None) -> str:
    """出力形式を解決する。優先順位はコマンドライン引数 > 設定ファイル > 既定。

    設定ファイルの値が不正な場合は、現象・対処方法・原因を示して終了する。
    """
    if cli_value is not None:
        return cli_value
    value = str(config.get("output_format", "markdown")).strip().lower()
    if value not in _VALID_OUTPUT_FORMATS:
        print(
            "出力形式の指定が不正です（現象）。"
            "--output-format オプションまたは設定ファイルの output_format に"
            " markdown / okf のいずれかを指定してください（対処方法）。"
            f"詳細: output_format={value!r}（原因）"
        )
        sys.exit(1)
    return value


def _is_within(path: Path, other: Path) -> bool:
    """path が other の配下（other 自身を除く）にあるか判定する。"""
    try:
        relative = path.relative_to(other)
    except ValueError:
        return False
    return str(relative) != "."


def _is_generated_bundle_dir(path: Path) -> bool:
    """ディレクトリが G2M-Export の生成した OKF バンドルか判定する。

    束ルート index.md のフロントマターに okf_version と x-g2m-* キーが
    あることで見分ける。過去のバンドルを次回のスキャンで再収録しないため。
    """
    index_path = path / "index.md"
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


def _exclude_generated_bundles(
    files: list, src_dir: Path, bundle_dir: Path, output_dir: Path, base_name: str
) -> list:
    """スキャン結果から今回・過去の OKF バンドル配下のファイルを除く。

    出力先がスキャン対象の配下にある場合に、生成済みバンドルが次回実行で
    再収録されて膨らむのを防ぐ。出力先ディレクトリに混在する通常の
    ソースファイルは除外しない。
    """
    past_bundle_re = re.compile(re.escape(base_name) + r"_okf(_\d{6}_\d{6}(_\d+)?)?$")
    output_resolved = output_dir.resolve()
    bundle_cache: dict = {}

    def is_bundle_dir(path: Path) -> bool:
        if path not in bundle_cache:
            bundle_cache[path] = (
                path == bundle_dir
                or (
                    path.parent == output_resolved
                    and past_bundle_re.match(path.name) is not None
                )
                or _is_generated_bundle_dir(path)
            )
        return bundle_cache[path]

    kept = []
    for file_path in files:
        # スキャン対象直下からファイルの親までの各階層がバンドルか確認する。
        # シンボリックリンク先が対象外でも落ちないよう、相対化はリンクを
        # 解決しないスキャン時のパスで行い、階層の比較だけ解決して行う
        relative = file_path.relative_to(src_dir)
        ancestors = [
            (src_dir / parent).resolve()
            for parent in relative.parents
            if str(parent) != "."
        ]
        if any(is_bundle_dir(ancestor) for ancestor in ancestors):
            continue
        kept.append(file_path)
    return kept


def export_okf_bundle(
    src_dir: Path,
    output_dir: Path,
    output_arg: str | None,
    base_name: str,
    repo_name: str,
    project_key: str,
    branch: str,
    commit: str,
    remote_url: str,
    is_git_repo: bool,
    overwrite: bool,
    stop_threshold_mb: float,
    ignore_patterns: list,
    binary_extensions: list,
    remote_path_prefix: str = "",
) -> None:
    """OKF v0.3 バンドル形式でエクスポートする。

    束ルートは、--output 指定時はそのパス（末尾の .md は取り除く）、
    未指定時は出力先ディレクトリ配下の ``<自動生成名>_okf/`` とする。
    上書き不許可時の扱いは従来形式に合わせ、明示指定で既存ならエラー、
    自動生成名ならタイムスタンプSuffix付きの別バンドルにする。
    """
    if output_arg:
        bundle_dir = Path(output_arg)
        if bundle_dir.suffix == ".md":
            bundle_dir = bundle_dir.with_suffix("")
        if not bundle_dir.is_absolute():
            bundle_dir = output_dir / bundle_dir
        if not overwrite and bundle_dir.exists():
            print(
                "出力先が既に存在します（現象）。"
                "既存のディレクトリを移動するか、--overwrite オプションを"
                f"指定してください（対処方法）。詳細: {bundle_dir} が既に"
                "存在します（原因）"
            )
            sys.exit(1)
    else:
        if overwrite:
            bundle_dir = output_dir / f"{base_name}_okf"
        else:
            suffix = datetime.now().strftime("_%y%m%d_%H%M%S")
            bundle_dir = output_dir / f"{base_name}_okf{suffix}"
            counter = 2
            while bundle_dir.exists():
                bundle_dir = output_dir / f"{base_name}_okf{suffix}_{counter}"
                counter += 1

    bundle_dir = bundle_dir.resolve()
    # 束ルートがスキャン対象自身やその親だと元の index.md などを上書きして
    # ソースを壊すため拒否する
    if bundle_dir == src_dir or _is_within(src_dir, bundle_dir):
        print(
            "出力先の指定が不正です（現象）。"
            "OKF形式の束ルートには、スキャン対象自身やその親ディレクトリは"
            "指定できません。別の出力先を指定してください（対処方法）。"
            f"詳細: 束ルート {bundle_dir} がスキャン対象 {src_dir} を含んでいます（原因）"
        )
        sys.exit(1)
    # スキャン対象配下の既存ディレクトリを束ルートにする場合、生成済み
    # バンドルでない index.md（元のソース）を上書きしないよう拒否する
    if (
        _is_within(bundle_dir, src_dir)
        and (bundle_dir / "index.md").exists()
        and not _is_generated_bundle_dir(bundle_dir)
    ):
        print(
            "出力先の指定が不正です（現象）。"
            "束ルートに指定したディレクトリには、生成済みバンドルではない"
            " index.md があります。元のファイルを上書きしないよう、"
            "別の出力先を指定してください（対処方法）。"
            f"詳細: {bundle_dir / 'index.md'}（原因）"
        )
        sys.exit(1)

    print(f"{src_dir} をスキャン中...")
    files = sorted(scan_files(src_dir, ignore_patterns, binary_extensions))
    # 今回・過去のバンドルが出力先配下にあっても再収録しない
    files = _exclude_generated_bundles(
        files, src_dir, bundle_dir, output_dir, base_name
    )
    print(f"{len(files)} 個のファイルが見つかりました。")

    writer = OkfWriter(stop_threshold_mb=stop_threshold_mb)
    written = writer.write(
        bundle_dir,
        src_dir,
        files,
        repo_name=repo_name,
        project_key=project_key or "",
        branch=branch or "",
        commit=commit,
        remote_url=remote_url or "",
        is_git_repo=is_git_repo,
        remote_path_prefix=remote_path_prefix,
    )
    if writer.truncated:
        print(
            f"全体サイズ制限 ({stop_threshold_mb} MB) を超えるため、"
            "スキャンを中断します。"
        )
    print(
        f"{bundle_dir} に OKF v0.3 バンドルとしてエクスポートされました。"
        f" (概念文書 {writer.exported_count} 件、index.md 含む全 {len(written)} 件)"
    )


def main():
    parser = argparse.ArgumentParser(
        description="G2M-Export: Gitリポジトリを単一のMarkdownファイルにエクスポートします。"
    )
    parser.add_argument(
        "src_dir",
        nargs="?",
        default=".",
        help="スキャン対象のディレクトリ (既定: カレントディレクトリ)",
    )
    parser.add_argument(
        "--config", default="g2m_config.yaml", help="設定ファイルのパス"
    )
    parser.add_argument("--output", help="出力するMarkdownファイルのパス")
    parser.add_argument("--output-dir", help="出力先のディレクトリ")
    parser.add_argument(
        "--output-format",
        choices=sorted(_VALID_OUTPUT_FORMATS),
        default=None,
        help="出力形式 (markdown: 従来の1ファイル統合形式 (既定), "
        "okf: OKF v0.3 バンドル形式)",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        default=None,
        help="既存の出力ファイルを上書きする",
    )
    parser.add_argument(
        "--no-overwrite",
        action="store_false",
        dest="overwrite",
        help="既存の出力ファイルを上書きしない (既定)",
    )
    parser.add_argument(
        "--max-mb",
        type=float,
        help="1ファイルあたりの最大サイズ(MB) (既定: 95.0)",
    )
    parser.add_argument(
        "--stop-threshold-mb",
        type=float,
        help="実行全体での処理合計サイズ上限(MB) (既定: 950.0)",
    )

    args = parser.parse_args()

    src_dir = Path(args.src_dir).resolve()

    config_path = Path(args.config)
    # 明示的に指定されていない場合、スキャン対象ディレクトリ直下の設定ファイルを優先的に探す
    if args.config == "g2m_config.yaml":
        src_config = src_dir / "g2m_config.yaml"
        if src_config.exists():
            config_path = src_config

    config = load_config(config_path)
    ignore_patterns = config.get("ignore_patterns", [])
    binary_extensions = config.get("binary_extensions", [])
    output_dir_config = config.get("output_dir", "output")
    overwrite_config = config.get("overwrite", False)
    max_mb_config = config.get("max_mb", 95.0)
    stop_threshold_mb_config = config.get("stop_threshold_mb", 950.0)

    # 優先順位: コマンドライン引数 > 設定ファイル > デフォルト
    overwrite = overwrite_config
    if args.overwrite is not None:
        overwrite = args.overwrite

    max_mb = args.max_mb if args.max_mb is not None else max_mb_config
    stop_threshold_mb = (
        args.stop_threshold_mb
        if args.stop_threshold_mb is not None
        else stop_threshold_mb_config
    )

    output_dir = Path(args.output_dir or output_dir_config)
    if not output_dir.is_absolute():
        # 出力ディレクトリが相対パスで指定された場合、カレントディレクトリを基準に解決する
        output_dir = Path.cwd() / output_dir

    output_format = resolve_output_format(config, args.output_format)

    git_root = get_git_root(src_dir)
    remote_url = ""
    branch = ""
    commit = ""
    if git_root:
        remote_url = get_remote_url(git_root)
        branch = get_current_branch(git_root)
        commit = get_current_commit(git_root)

    # 自動生成名の材料（従来形式のファイル名とOKF形式のバンドル名で共用する）
    if git_root:
        proj_key, repo_name = parse_repo_info(remote_url)
        if not repo_name:
            repo_name = git_root.name
        if proj_key:
            base_name = f"【Repo】 {proj_key}_{repo_name}"
        else:
            base_name = f"【Repo】 {repo_name}"
    else:
        proj_key, repo_name = None, src_dir.name
        base_name = f"【Dir】 {src_dir.name}"

    if output_format == "okf":
        export_okf_bundle(
            src_dir=src_dir,
            output_dir=output_dir,
            output_arg=args.output,
            base_name=base_name,
            repo_name=repo_name,
            project_key=proj_key,
            branch=branch,
            commit=commit,
            remote_url=remote_url,
            is_git_repo=git_root is not None,
            overwrite=overwrite,
            stop_threshold_mb=stop_threshold_mb,
            ignore_patterns=ignore_patterns,
            binary_extensions=binary_extensions,
            remote_path_prefix=(
                src_dir.relative_to(git_root).as_posix()
                if git_root and src_dir != git_root
                else ""
            ),
        )
        return

    if args.output:
        output_path_base = Path(args.output)
        if not output_path_base.is_absolute():
            output_path_base = output_dir / output_path_base
    else:
        # 出力先が指定されていない場合、Gitリポジトリ名やディレクトリ名に基づいたファイル名を自動生成する
        if not overwrite:
            # 実行時点のタイムスタンプを取得 (Suffix用)
            now = datetime.now()
            suffix = now.strftime("_%y%m%d_%H%M%S")
            filename = f"{base_name}{suffix}.md"
        else:
            filename = f"{base_name}.md"

        output_path_base = output_dir / filename

    # 上書き不許可時にファイルが既に存在するかチェック (分割なしの場合のベースパス)
    if not overwrite and output_path_base.exists():
        print(
            f"出力ファイルが既に存在します（現象）。既存のファイルを移動するか、--overwrite オプションを指定してください（対処方法）。詳細: {output_path_base} が既に存在します（原因）"
        )
        sys.exit(1)

    # 出力先ディレクトリの作成
    try:
        output_path_base.parent.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        print(
            f"出力先ディレクトリの作成に失敗しました（現象）。権限を確認してください（対処方法）。詳細: {e}（原因）"
        )
        sys.exit(1)

    # 上書き許可時、古い分割ファイル（_2.md, _3.md など）が残っている場合は削除する
    if overwrite and output_path_base.parent.exists():
        for p in output_path_base.parent.iterdir():
            if (
                p.is_file()
                and p.name.startswith(output_path_base.stem + "_")
                and p.name.endswith(output_path_base.suffix)
            ):
                idx_str = p.stem[len(output_path_base.stem) + 1 :]
                if idx_str.isdigit():
                    try:
                        p.unlink()
                    except OSError:
                        pass

    print(f"{src_dir} をスキャン中...")
    files = sorted(scan_files(src_dir, ignore_patterns, binary_extensions))
    print(f"{len(files)} 個のファイルが見つかりました。")

    max_bytes = max_mb * 1024 * 1024
    stop_threshold_bytes = stop_threshold_mb * 1024 * 1024
    total_bytes_written = 0
    file_index = 1
    current_content = []
    current_content_bytes = 0

    header = generate_header(git_root.name if git_root else src_dir.name)
    header_bytes = len(header.encode("utf-8"))

    def get_output_path(base_path: Path, index: int) -> Path:
        if index == 1:
            return base_path
        return base_path.with_name(f"{base_path.stem}_{index}{base_path.suffix}")

    def flush_content(content_list, index):
        nonlocal total_bytes_written
        content_str = "\n".join(content_list)
        out_path = get_output_path(output_path_base, index)

        # 書き込み可能か事前にチェックする (J2Mの仕様に合わせて各分割ファイルでもチェック)
        if not overwrite and out_path.exists():
            print(
                f"出力ファイルが既に存在します（現象）。既存のファイルを移動するか、--overwrite オプションを指定してください（対処方法）。詳細: {out_path} が既に存在します（原因）"
            )
            sys.exit(1)

        try:
            if out_path.exists():
                with open(out_path, "r+", encoding="utf-8"):
                    pass
            else:
                with open(out_path, "a", encoding="utf-8"):
                    pass
        except OSError as e:
            print(
                f"出力ファイルへのアクセス権限がないか、ファイルがロックされています（現象）。出力先の権限や他プログラムでの利用状況を確認してください（対処方法）。詳細: {e}（原因）"
            )
            sys.exit(1)

        try:
            write_to_file(out_path, content_str)
            written_size = len(content_str.encode("utf-8"))
            total_bytes_written += written_size
            print(
                f"{out_path} にエクスポートされました。 ({written_size / (1024 * 1024):.2f} MB)"
            )
        except OSError as e:
            print(
                f"ファイルの書き出しに失敗しました（現象）。出力先ディレクトリの権限やディスク容量を確認してください（対処方法）。詳細: {e}（原因）"
            )
            sys.exit(1)

    current_content.append(header)
    current_content_bytes += header_bytes

    for file_path in files:
        section = generate_file_section(src_dir, file_path, remote_url, branch)
        section_bytes = len(section.encode("utf-8"))

        # 全体制限のチェック
        if (
            total_bytes_written + current_content_bytes + section_bytes
            > stop_threshold_bytes
        ):
            print(
                f"全体サイズ制限 ({stop_threshold_mb} MB) を超えるため、スキャンを中断します。"
            )
            break

        # 1ファイル制限のチェック
        if (
            current_content_bytes + section_bytes > max_bytes
            and len(current_content) > 1
        ):
            # 現在の内容を書き出し、新しいファイルを開始
            flush_content(current_content, file_index)
            file_index += 1
            current_content = [header, section]
            current_content_bytes = header_bytes + section_bytes
        else:
            current_content.append(section)
            current_content_bytes += section_bytes

    if current_content and len(current_content) > 1:
        flush_content(current_content, file_index)
    elif file_index == 1 and current_content:
        # ファイルが1つも見つからなかった場合でも、ヘッダーのみ出力するか？
        # 現状のJ2Mの挙動に合わせるなら、ヘッダーのみでも出力する。
        # ただし、filesが空の場合は len(current_content) == 1 (headerのみ)
        flush_content(current_content, file_index)


if __name__ == "__main__":
    main()
