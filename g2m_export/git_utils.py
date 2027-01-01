import re
from pathlib import Path
from urllib.parse import quote, urlsplit, urlunsplit


def get_git_root(start_path: Path) -> Path:
    """指定されたパスから親ディレクトリに向かって探索し、Gitリポジトリのルート（.gitが存在する場所）を特定する。"""
    curr = start_path.resolve()
    while curr != curr.parent:
        if (curr / ".git").is_dir():
            return curr
        curr = curr.parent
    return None


def get_remote_url(git_root: Path) -> str:
    """gitコマンドを使用せずに .git/config から直接 origin リモートのURLを取得する。"""
    config_path = git_root / ".git" / "config"
    if not config_path.exists():
        return None

    with open(config_path, "r", encoding="utf-8", errors="ignore") as f:
        content = f.read()

    # セクション [remote "origin"] 内の url 属性を探す
    match = re.search(
        r'\[remote\s+"?origin"?\][^\[]*url\s*=\s*(\S+)', content, re.MULTILINE
    )
    if match:
        url = match.group(1)
        # Git設定では値を二重引用符で囲めるため、囲まれていれば外す
        if len(url) >= 2 and url.startswith('"') and url.endswith('"'):
            url = url[1:-1]
        return url
    return None


def get_current_branch(git_root: Path) -> str:
    """gitコマンドを使用せずに .git/HEAD から現在のブランチ名を取得する。"""
    head_path = git_root / ".git" / "HEAD"
    if not head_path.exists():
        return None

    with open(head_path, "r", encoding="utf-8", errors="ignore") as f:
        content = f.read().strip()

    if content.startswith("ref: "):
        # 'ref: refs/heads/master' 形式からブランチ名のみを取り出す
        ref_prefix = "refs/heads/"
        if ref_prefix in content:
            return content[content.find(ref_prefix) + len(ref_prefix) :].strip()
        return content[len("ref: ") :].strip()
    # デタッチドHEAD状態などの場合はコミットハッシュが直接書かれている
    return content


def get_current_commit(git_root: Path) -> str:
    """gitコマンドを使用せずに .git 配下から HEAD のコミットハッシュを取得する。

    デタッチドHEADでは .git/HEAD に直接書かれたハッシュを、通常時は
    HEAD の参照先（.git/refs/... の loose ref、無ければ .git/packed-refs）
    を読む。取得できない場合は空文字を返す。
    """
    git_dir = git_root / ".git"
    head_path = git_dir / "HEAD"
    if not head_path.exists():
        return ""

    try:
        content = head_path.read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        return ""

    if not content.startswith("ref: "):
        # デタッチドHEAD状態ではコミットハッシュが直接書かれている
        return content if _is_commit_hash(content) else ""

    ref = content[len("ref: ") :].strip()
    # 参照名が .git 配下を指していることだけを確認する（想定外の値は読まない）
    if not ref.startswith("refs/") or ".." in ref.split("/"):
        return ""

    loose_ref_path = git_dir / ref
    if loose_ref_path.exists():
        try:
            value = loose_ref_path.read_text(encoding="utf-8", errors="ignore").strip()
        except OSError:
            return ""
        return value if _is_commit_hash(value) else ""

    packed_refs_path = git_dir / "packed-refs"
    if packed_refs_path.exists():
        try:
            lines = packed_refs_path.read_text(
                encoding="utf-8", errors="ignore"
            ).splitlines()
        except OSError:
            return ""
        for line in lines:
            # 形式: "<ハッシュ> <参照名>"（# はコメント、^ はpeeled行）
            parts = line.split()
            if len(parts) == 2 and parts[1] == ref and _is_commit_hash(parts[0]):
                return parts[0]
    return ""


def _is_commit_hash(value: str) -> bool:
    """文字列がコミットハッシュ（SHA-1 40桁またはSHA-256 64桁の16進数）か判定する。"""
    return bool(re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", value))


def sanitize_remote_url(url: str) -> str:
    """SSH形式のURLをHTTPS形式に変換し、.gitサフィックスを削除する。

    HTTP(S) URLに埋め込まれた認証情報（ユーザー情報）は、出力に残らないよう
    除去する。HTTP(S)のスキームとポート番号は維持し、SSH/git形式だけを
    HTTPSに変換する。安全に解釈できないURLは空文字を返し、出典URLを
    出力しない。
    """
    if not url:
        return ""
    url = url.strip()
    if len(url) >= 2 and url[0] == url[-1] and url[0] in ("'", '"'):
        url = url[1:-1]

    # SCP形式: git@github.com:user/repo.git -> https://github.com/user/repo
    scp_match = re.match(r"^[^/@:]+@([^/:]+):(.+)$", url)
    if scp_match:
        url = f"https://{scp_match.group(1)}/{scp_match.group(2)}"

    try:
        parts = urlsplit(url)
        hostname = parts.hostname
        port = parts.port
    except ValueError:
        # 不正なポートや閉じていない角括弧など、解釈できないURLでは
        # 出典URLを省略して処理を継続する
        return ""
    if parts.scheme in ("http", "https", "ssh", "git") and hostname:
        host = hostname
        if ":" in host:
            # IPv6ホストは角括弧で囲まないと無効なURLになる
            host = f"[{host}]"
        # SSH/git のポートはHTTPSのポートとは限らないため引き継がない
        if parts.scheme in ("http", "https") and port:
            host = f"{host}:{port}"
        scheme = parts.scheme if parts.scheme in ("http", "https") else "https"
        url = urlunsplit((scheme, host, parts.path, "", ""))
    elif "://" in url or "@" in url.split("/", 1)[0]:
        # 認証情報を安全に除去できるか分からない形式は出力しない
        return ""

    url = url.removesuffix(".git")

    return url


def get_file_remote_url(remote_url: str, branch: str, relative_path: str) -> str:
    """リモートリポジトリ（GitHub/Bitbucket等）のWebビューでファイルを表示するためのURLを構築する。"""
    if not remote_url or not branch:
        return ""

    base_url = sanitize_remote_url(remote_url)
    if not base_url:
        # 安全に解釈できないoriginでは出典URLを生成しない
        return ""
    # 空白や # などを含むブランチ名・パスでもリンクが壊れないようエンコードする
    quoted_branch = quote(branch, safe="/")
    quoted_path = quote(relative_path, safe="/")

    # プロバイダーごとのパス形式の違いを吸収する
    if "github.com" in base_url or "gitlab.com" in base_url:
        return f"{base_url}/blob/{quoted_branch}/{quoted_path}"
    elif "bitbucket.org" in base_url:
        return f"{base_url}/src/{quoted_branch}/{quoted_path}"
    else:
        # 未知のプロバイダーについては、GitHubに多い blob 形式をデフォルトとする
        return f"{base_url}/blob/{quoted_branch}/{quoted_path}"


def parse_repo_info(url: str):
    """リモートURLから、命名に使用するプロジェクト名（キー）とリポジトリ名を抽出する。"""
    if not url:
        return None, None

    # 末尾のスラッシュを削除し、.git サフィックスを除去
    url = url.rstrip("/")
    url = url.removesuffix(".git")

    # Bitbucket Server (projects/KEY/repos/NAME)
    match = re.search(r"/projects/([^/]+)/repos/([^/]+)", url)
    if match:
        return match.group(1), match.group(2)

    # Bitbucket Server (scm/KEY/NAME)
    match = re.search(r"/scm/([^/]+)/([^/]+)", url)
    if match:
        return match.group(1), match.group(2)

    # Bitbucket Cloud (bitbucket.org/WORKSPACE/REPO)
    if "bitbucket.org" in url:
        # プロトコルとホストを除去
        path = re.sub(r"^.*bitbucket\.org[:/]", "", url)
        parts = path.strip("/").split("/")
        if len(parts) >= 2:
            return parts[0], parts[1]

    # GitHub or others: 最後のスラッシュ以降をリポジトリ名とする
    # git@github.com:user/repo -> repo
    # https://github.com/user/repo -> repo
    repo_name = url.split("/")[-1].split(":")[-1]
    return None, repo_name
