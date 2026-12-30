#!/usr/bin/env python3
"""Bash と PowerShell の PreToolUse フック。git の add・commit・reset を検査する。

ファイル全体の不変則: 許した正規形以外は理由を返して deny し、迷う形は deny 側に倒す。add・commit と
認識できない形は検査を受けずに素通りする——素通りは安全の判定ではない。

使い方: Bash と PowerShell の PreToolUse フックとして登録する。--selftest で自己テスト——検査に使う
追跡下のファイルは一時リポジトリへ自分で用意するので、置き場所とカレントディレクトリを選ばない。
"""

import hashlib
import importlib.util
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from collections import namedtuple
from pathlib import Path

CONTROL_CHARS = ";&|<>\n"
GLOB_CHARS = "*?[]{}"
WORKER = "commit-worker"
HYGIENE_HOOK = Path(__file__).resolve().parent / "guard-artifact-hygiene.py"
ISSUE_HOOK = Path(__file__).resolve().parent / "guard-harness-issue.py"
RELATIVE_REFERENCE_GROUP = "P2"
# 「グラウンド」を含む語(バックグラウンド等)はレビューのラウンド番号ではない。
WORK_PROCESS_STEP = re.compile(r"Step\s*[0-9]|ステップ\s*[0-9]|(?<!グ)ラウンド")
JAPANESE_CHAR = re.compile(r"[぀-ヿ㐀-䶿一-鿿]")
TARGET_WORD = re.compile(r"(?<![\w-])(add|commit)(?![\w-])")
ESCAPE_NEWLINE = "\\n"
TRAILER_PREFIX = "co-authored-by:"
TRAILER_SHAPE = re.compile(
    r"co-authored-by:\s*claude\s+[^<>\s][^<>]*\s<noreply@anthropic\.com>", re.IGNORECASE
)
PLACEHOLDER_SUBJECT = re.compile(
    r"(?:テスト|てすと|ﾃｽﾄ|試験|試行|試し|動作確認|ダミー|だみー|サンプル|仮|あ+)"
    r"(?:行|番|目|文|コミット|メッセージ)?"
)
# Python の \w は日本語を含むので、\W は約物だけを残す。
SUBJECT_FILLER = re.compile(r"[\s\d\W_]+")
LEAKED_COMMAND_PREFIX = re.compile(r"^(?:git\s*commit\b|git(?=[^\x00-\x7f])|-m\b)", re.IGNORECASE)
# Claude Code は許可リスト照合の前にこれらの一部(2.1.x では env・time・timeout・nice・nohup・stdbuf)を剥がす。
# 許可リストに add/commit の glob を置いたリポジトリでは、剥がされる語がこの集合から漏れると、内側の
# add/commit がその glob に一致して自動実行される。
WRAPPERS = {
    "command", "builtin", "env", "exec", "time", "timeout", "nice", "ionice",
    "nohup", "setsid", "stdbuf", "xargs", "sudo", "doas", "taskset", "chrt",
    "!", "coproc",
}
# シェルの制御演算子・cd・サブシェルの開き括弧の後は、次の git が新しいコマンドの先頭になる。
CONTROL_OR_WRAPPER = {"cd", "&&", "||", ";", "|", "&", "("}
GIT_VALUE_OPTIONS = {
    "-C", "-c", "--git-dir", "--work-tree", "--namespace",
    "--super-prefix", "--exec-path", "--config-env",
}
REPOSITION_OPTIONS = {"-C", "--git-dir", "--work-tree"}
# diff・log・show は除く。対象リポジトリの設定が指す textconv・ext-diff・gpg を無フラグで起動しうる。
REPOSITION_READONLY = {
    "status", "blame", "grep", "cat-file", "ls-files", "ls-tree",
    "rev-parse", "rev-list", "merge-base", "describe", "shortlog",
}
# grep・cat-file の --textconv と --filters は外部ドライバを起動する。git は一意な短縮形も受け付ける。
REPOSITION_UNSAFE_LONG = ("--open-files-in-pager", "--filters", "--textconv")
SEGMENT = re.compile(r"""
    ((?: '[^']*' | "(?:\\.|[^"\\])*" | \\. | (?<=[^\s;&|()])\# | [^'"\\\n;&|(){}`#] )+)
    | \#[^\n]*
    """, re.DOTALL | re.VERBOSE)
LEADING_KEYWORDS = re.compile(r"\s*(?:(?:if|then|elif|else|while|until|do)\s+)*")
GIT_WORD = re.compile(r"(?<![\w.-])git(?:\.exe)?(?![\w-])", re.IGNORECASE)
COMMIT_WORD = re.compile(r"(?<![\w-])commit(?![\w-])", re.IGNORECASE)
PS_WRITE_WORD = re.compile(r"(?<![\w-])(?:add|commit|reset)(?![\w-])", re.IGNORECASE)
PS_DENY_REASON = (
    "A PowerShell command that mentions git together with add, commit or reset is denied, "
    "read-only invocations included: this guard tokenizes POSIX shell syntax, so it cannot tell "
    "the two apart in PowerShell quoting, and the commit worker is allowed to issue git writes "
    "only through the Bash tool. Re-issue the plain command with the Bash tool; do not route it "
    "through PowerShell, a child shell, or any other indirection."
)
COMMIT_CALLER_DENY_REASON = (
    "git と commit が同居するコマンドを通すのは flow:commit-worker サブエージェントからの発行だけで、"
    "この呼び出しはそこから来ていない。コミットが目的なら flow:commit スキルを起動して委譲すること。"
    "読み取りが目的なら、git と commit を同じ呼び出しに含めない形で出し直すこと。コミットを"
    "子シェル・別のツール・別種のサブエージェント経由で出し直して回避しないこと。"
)
NOT_PLAIN_REASON = "Use plain git add/commit from the repository cwd"
AMEND_FORM_REASON = (
    "The only amend this guard allows is git commit --amend -m <message>, written in exactly that "
    "order with a single -m: it rewrites the message of the commit you just made and nothing "
    "else. Drop the other arguments (--no-edit, -F, -a, -- <file>, a second -m) and re-issue that "
    "form. Do not reach for git reset or a rebase instead."
)
AMEND_NOT_OWN_REASON = (
    "git commit --amend is allowed only on the commit this invocation created itself, and HEAD is "
    "not that commit: either you have not committed here yet, or HEAD moved after your commit. Do "
    "not amend it, and do not use git reset or a rebase to reach your own commit: stop and report "
    "what HEAD holds -- another session may be working in this worktree."
)
AMEND_INDEX_REASON = (
    "git commit --amend is allowed only while nothing is staged, so that it rewrites the message "
    "and never the committed content. The index holds staged changes, which the amend would sweep "
    "into the commit you already made. Commit them separately; do not unstage them to get past "
    "this."
)
AMEND_PUBLISHED_REASON = (
    "HEAD is contained in a remote-tracking ref, so the commit is already published and amending "
    "it would rewrite history other clones hold. Stop and report it instead."
)
AMEND_UNKNOWN_REASON = (
    "git did not report the state this amend must be checked against (the staged set, HEAD and "
    "its parent, or the remote-tracking refs containing HEAD), so the commit cannot be shown to "
    "be yours and the rewrite message-only. Report the failure instead of retrying."
)
RECORD_DIR = "flow-guard-git-write"
RECORD_MAX_AGE = 7 * 24 * 60 * 60
AmendState = namedtuple("AmendState", "index_clean own_head published")


def _is_unsafe_reposition_arg(arg):
    """読み取り専用のサブコマンドでも外部ヘルパを起動する引数か。"""
    if arg.startswith("-O"):
        return True
    name = arg.split("=", 1)[0]
    return name.startswith("--") and len(name) >= 3 and any(
        long_opt.startswith(name) for long_opt in REPOSITION_UNSAFE_LONG
    )


def _has_shell_syntax(text):
    """引用符の外に制御演算子か展開があるか。"""
    single = double = False
    i = 0
    while i < len(text):
        char = text[i]
        if char == "\\" and not single and i + 1 < len(text):
            i += 2
            continue
        if char == "'" and not double:
            single = not single
        elif char == '"' and not single:
            double = not double
        elif not single and char in "$`":
            return True
        elif not single and not double and char in CONTROL_CHARS:
            return True
        i += 1
    return single or double


def _tokens(command):
    lexer = shlex.shlex(command.replace("\\\n", ""), posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    return list(lexer)


def _is_git(token):
    name = token.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return name in {"git", "git.exe"}


def _is_plain_git(token):
    return token == "git"


def _mentions_target(tokens):
    """素の形でない add/commit の呼び出しを、安全側に倒して見分ける。"""
    for index, token in enumerate(tokens):
        if not _is_git(token):
            continue
        pos = index + 1
        while pos < len(tokens) and tokens[pos].startswith("-"):
            option = tokens[pos].split("=", 1)[0]
            pos += 1
            if option in GIT_VALUE_OPTIONS and "=" not in tokens[pos - 1]:
                pos += 1
        if pos >= len(tokens):
            continue
        subcommand = tokens[pos]
        if "$" in subcommand or "`" in subcommand:
            return True
        if subcommand not in {"add", "commit"}:
            continue
        prefix = tokens[:index]
        if (
            index == 0
            or not _is_plain_git(token)
            or any(item in WRAPPERS or item in CONTROL_OR_WRAPPER for item in prefix)
            or any(re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", item) for item in prefix)
        ):
            return True
    return False


def _mentions_reset(tokens):
    """git が実際に reset を走らせる形か。echo の引数のような言及は含めない。"""
    for index, token in enumerate(tokens):
        if not _is_git(token):
            continue
        pos = index + 1
        while pos < len(tokens) and tokens[pos].startswith("-"):
            option = tokens[pos].split("=", 1)[0]
            pos += 1
            if option in GIT_VALUE_OPTIONS and "=" not in tokens[pos - 1]:
                pos += 1
        if pos >= len(tokens):
            continue
        if tokens[pos] != "reset":
            continue
        prefix = tokens[:index]
        if (
            index == 0
            or not _is_plain_git(token)
            or any(item in WRAPPERS or item in CONTROL_OR_WRAPPER for item in prefix)
            or any(re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", item) for item in prefix)
        ):
            return True
    return False


def _mentions_repositioned_git(command, tokens):
    """別のリポジトリへ移した git の呼び出しのうち、読み取り専用と示せないもの。

    読み取り専用としての除外が効くのは、コマンド全体にシェル構文も括弧も無いときだけ。
    除外に外れた再配置は、呼び出しへの到達可能性を調べずに deny する。
    """
    single_invocation = not _has_shell_syntax(command) and "(" not in tokens and ")" not in tokens
    for index, token in enumerate(tokens):
        if not _is_git(token):
            continue
        repositioned = False
        pos = index + 1
        while pos < len(tokens) and tokens[pos].startswith("-"):
            option = tokens[pos].split("=", 1)[0]
            if option in REPOSITION_OPTIONS or option.startswith("-C"):
                repositioned = True
            pos += 1
            if option in GIT_VALUE_OPTIONS and "=" not in tokens[pos - 1]:
                pos += 1
        if not repositioned:
            continue
        if single_invocation and pos < len(tokens) and tokens[pos] in REPOSITION_READONLY:
            rest = tokens[pos + 1:]
            if not any(_is_unsafe_reposition_arg(arg) for arg in rest):
                continue
        return True
    return False


def _tracked_file(root, path):
    """パスが追跡下の1ファイルを正確に指すか。削除済みの登録も含む。"""
    relative = path.relative_to(root).as_posix()
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z", "--error-unmatch", "--", relative],
            capture_output=True,
            check=False,
        )
    except OSError:
        return False
    # git はパスを UTF-8 バイトで出す。text=True はロケールの符号化で壊す。
    entries = [entry for entry in result.stdout.split(b"\0") if entry]
    return result.returncode == 0 and entries == [relative.encode("utf-8")]


def _work_tree(cwd):
    """cwd を含む作業ツリーの最上位と、そのリポジトリの管理ディレクトリ。git が答えられなければ None。"""
    out = _git_out(cwd, ["rev-parse", "--show-toplevel", "--git-common-dir"])
    lines = out.splitlines() if out else []
    if len(lines) != 2:
        return None
    # 管理ディレクトリは、cwd からの相対で返ることがある。
    return Path(lines[0]).resolve(), (Path(cwd) / lines[1]).resolve()


def _judged_place(data, command):
    """判定に使うルートと、コマンドの相対パスの起点と、git がプロジェクトと別のリポジトリで動くか。"""
    # CLAUDE_PROJECT_DIR は、セッションが同じリポジトリの別の作業ツリーへ移っても元の場所を指す。
    project = os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()
    cwd = data.get("cwd")
    # PreToolUse は Bash の呼び出しのたびに走り、git の起動がその待ち時間になる。
    if isinstance(cwd, str) and cwd and isinstance(command, str) and "git" in command:
        here, home = _work_tree(cwd), _work_tree(project)
        if here:
            return here[0], cwd, home is None or here[1] != home[1]
    return project, project, False


def _safe_add(args, root, base):
    """安全な add が名指ししたパスをリポジトリ相対の POSIX で返す。安全でなければ None。

    base は相対パスの起点。

    シンボリックリンクや、インデックスと大文字小文字の異なる綴りでは、返す綴りがインデックスの持つ
    綴りと一致しない。呼び出し側の比較でステージ項目が名指しされていない側へ落ち、その add は止まる。
    """
    if len(args) < 2 or args[0] != "--":
        return None
    root, base = Path(root).resolve(), Path(base).resolve()
    named = []
    for raw_path in args[1:]:
        if (
            not raw_path
            or Path(raw_path).is_absolute()
            or raw_path.startswith(("~", ":"))
            or any(char in raw_path for char in GLOB_CHARS)
        ):
            return None
        path = (base / raw_path).resolve(strict=False)
        try:
            relative = path.relative_to(root).as_posix()
        except ValueError:
            return None
        if path.is_symlink() or path.is_file():
            named.append(relative)
            continue
        if path.is_dir() or not _tracked_file(root, path):
            return None
        named.append(relative)
    return named


def _staged_paths(root):
    """インデックスに現在ステージされている、名指しできるパス。git が答えられなければ None。

    ステージ済みの削除は含めない——git add はインデックスがもう持たないパスを名指しできない。
    None のときは検査を飛ばす。既に許されていた形を、git が答えられないことで塞がないため。
    """
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "diff", "--cached", "--name-only", "--diff-filter=d", "-z"],
            capture_output=True,
            check=False,
        )
    except OSError:
        return None
    if result.returncode != 0:
        return None
    # git はパスを UTF-8 で出す。text=True はロケールの符号化で復号してしまう。
    return [entry.decode("utf-8", "replace") for entry in result.stdout.split(b"\0") if entry]


def _staged_deletions(args, root, base):
    try:
        root, base = Path(root).resolve(), Path(base).resolve()
        result = subprocess.run(
            ["git", "-C", str(root), "diff", "--cached", "--name-only", "--diff-filter=D", "-z"],
            capture_output=True,
            check=False,
        )
        deleted = {entry.decode("utf-8", "replace") for entry in result.stdout.split(b"\0") if entry}
        named = [(base / raw).resolve(strict=False).relative_to(root).as_posix() for raw in args[1:]]
    except (OSError, ValueError):
        return []
    return [path for path in named if path in deleted]


def _unnamed_staged(named, staged):
    """この add が名指ししていないステージ済みパス。staged が None なら空。"""
    if staged is None:
        return []
    already = set(named)
    return sorted(path for path in staged if path not in already)


def _shared_index_reason(unnamed):
    listed = ", ".join(unnamed[:10]) + (", ..." if len(unnamed) > 10 else "")
    return (
        f"The index already holds staged paths this command does not name: {listed}. The index is "
        "one shared state per worktree and git commit takes all of it, so these entries would ride "
        "into your commit, and what you stage now can be swept into a commit made by whoever "
        "staged them. Do not retry until you know where they came from: run git status, and if "
        "they are not yours, stop and tell the user (another session may be working in this "
        "worktree) instead of committing or unstaging them. If they do belong in this commit, "
        "name every intended file in one git add -- <files>."
    )


def _git_out(root, args):
    """git の標準出力を文字列で返す。起動できないか終了コードが非0なら None。"""
    try:
        result = subprocess.run(
            ["git", "-C", str(root), *args], capture_output=True, check=False)
    except OSError:
        return None
    if result.returncode != 0:
        return None
    # git は参照名もパスも UTF-8 バイトで出す。text=True はロケールの符号化で壊す。
    return result.stdout.decode("utf-8", "replace")


def _record_path(root, data):
    """この発行元が作ったコミットを控える先。発行元を特定できなければ None。

    鍵は作業ツリー・セッション・発行元の識別子。どれも突き合わせるだけで、値が何を表すかには
    依らない。
    """
    agent_id = data.get("agent_id") if isinstance(data, dict) else None
    if not isinstance(agent_id, str) or not agent_id.strip():
        return None
    session_id = data.get("session_id")
    session_id = session_id.strip() if isinstance(session_id, str) else ""
    key = hashlib.sha256(
        f"{Path(root).resolve()}\0{session_id}\0{agent_id.strip()}".encode("utf-8")).hexdigest()
    return Path(tempfile.gettempdir()) / RECORD_DIR / f"{key[:32]}.head"


def _prune_records(directory):
    threshold = time.time() - RECORD_MAX_AGE
    try:
        entries = list(directory.iterdir())
    except OSError:
        return
    for entry in entries:
        try:
            if entry.is_file() and entry.stat().st_mtime < threshold:
                entry.unlink()
        except OSError:
            continue


def _record_head(root, data):
    """通した commit が作るコミットの親になる sha を控える。amend の対象の見分けに使う。

    コミットがまだ無ければ空を控える。git が答えられなかったときも空になるが、空の記録で許すのは
    親を持たない HEAD の amend だけなので、安全側へ落ちる。
    """
    path = _record_path(root, data)
    if path is None:
        return
    head = _git_out(root, ["rev-parse", "--verify", "HEAD"]) or ""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        _prune_records(path.parent)
        path.write_text(head.strip(), encoding="utf-8")
    except OSError:
        pass


def _head_is_own(root, data):
    """HEAD がこの発行元自身の作ったコミットか。git が答えられなければ None。

    記録が無い(この発行でまだコミットしていない)ときは False。記録と一致するのは、控えた時点の
    HEAD をただ1つの親に持つコミットだけで、その後に誰かが積んだコミットは一致しない。
    """
    path = _record_path(root, data)
    if path is None:
        return False
    try:
        recorded = path.read_text(encoding="utf-8").strip()
    except OSError:
        return False
    out = _git_out(root, ["rev-list", "--parents", "-n", "1", "HEAD"])
    if out is None:
        return None
    parts = out.split()
    if not parts:
        return None
    parents = parts[1:]
    if not recorded:
        return not parents
    return len(parents) == 1 and parents[0] == recorded


def _index_clean(root):
    """インデックスが HEAD と同じか。git が答えられなければ None。"""
    out = _git_out(root, ["diff", "--cached", "--name-only", "-z"])
    if out is None:
        return None
    return not out.strip("\0")


def _head_published(root):
    """HEAD を含むリモート追跡参照があるか。git が答えられなければ None。"""
    out = _git_out(root, ["branch", "--remotes", "--contains", "HEAD"])
    if out is None:
        return None
    return bool(out.strip())


def _amend_state(root, data):
    """amend を許す条件の実測。"""
    return AmendState(_index_clean(root), _head_is_own(root, data), _head_published(root))


def _is_plain_commit(command):
    """素の(amend でない)git commit か。通した後に HEAD を控えるかの判定に使う。"""
    try:
        tokens = _tokens(command)
    except ValueError:
        return False
    return (
        len(tokens) >= 2
        and _is_plain_git(tokens[0])
        and tokens[1] == "commit"
        and "--amend" not in tokens
    )


def _safe_commit(args):
    return len(args) == 2 and args[0] == "-m" and bool(args[1].strip())


def _probe_subject_problem(subject):
    """件名が使い捨ての語だけなら deny 理由を返す。そうでなければ None。

    語彙による判定なので、別の言い回しで書かれた試行コミットはここでは捕まえない。
    """
    core = SUBJECT_FILLER.sub("", subject)
    if not core or not PLACEHOLDER_SUBJECT.fullmatch(core):
        return None
    return (
        "Commit subject is a placeholder, so this reads as a commit issued to try out the command "
        "form rather than to record the drafted message. With changes staged, every git commit is "
        "a real commit: git reset is denied and --amend rewrites only the message, so the commit "
        "it leaves in history stays. Do not probe with a commit: re-issue the message drafted "
        "from the diff, or stop and report the "
        "deny reason you cannot get past."
    )


def _message_format_problem(message):
    """メッセージの行構造かトレーラが規約から外れていれば deny 理由を返す。そうでなければ None。

    トレーラが無いメッセージも deny する。トレーラを消すことが他の deny の抜け道にならないように。
    """
    if ESCAPE_NEWLINE in message:
        return (
            "Commit message contains escape notation (backslash n). Inside the single-quoted -m "
            "argument a backslash is literal, so those two characters are committed as text "
            "instead of breaking the line. Re-issue the SAME message with real line breaks; do not "
            "shorten it or drop the body or the Co-Authored-By trailer to get past this. To "
            "describe the escape sequence in the prose itself, spell it out in words."
        )
    lines = [line for line in message.split("\n") if line.strip()]
    if len(lines) >= 2 and lines[-1].lower().startswith(TRAILER_PREFIX):
        if TRAILER_SHAPE.fullmatch(lines[-1].rstrip()):
            return None
        return (
            "Co-Authored-By trailer is malformed. Re-issue the SAME message with the trailer "
            "written as the token Co-Authored-By: followed by Claude and then your own model name "
            "as plain text, and then the address noreply@anthropic.com in angle brackets. Every "
            "part is required: keep the Claude prefix and the model name, and do not put the model "
            "name in angle brackets or drop the address."
        )
    if TRAILER_PREFIX in message.lower():
        return (
            "The Co-Authored-By trailer must be the last non-empty line, must start that line, and "
            "must sit below the subject. Here it does not: either the drafted line breaks were "
            "lost, or the trailer is not at the end. Re-issue the SAME message with real line "
            "breaks and the trailer as its final line."
        )
    return (
        "Commit message must end with a Co-Authored-By trailer on its own line, written as the "
        "token Co-Authored-By: followed by Claude and then your own model name as plain text, and "
        "then the address noreply@anthropic.com in angle brackets. Add it -- dropping it is not a "
        "way past another denial."
    )


def work_process_references(message):
    """メッセージに残る、書式が固定された作業過程参照・相対参照の語。衛生フックを読めなければ None。"""
    try:
        spec = importlib.util.spec_from_file_location("_hygiene", HYGIENE_HOOK)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        atoms = [atom for atom in module.ATOMS if atom.exempt_group == RELATIVE_REFERENCE_GROUP]
    except (OSError, AttributeError, ImportError, SyntaxError, ValueError, TypeError):
        return None
    found = [atom.label for atom in atoms if atom.pattern.search(message)]
    step = WORK_PROCESS_STEP.search(message)
    return found + [step.group(0)] if step else found


def _classify_message(message):
    """コミットメッセージの検査。素の commit と amend が共有する。"""
    subject = message.split("\n", 1)[0]
    if not JAPANESE_CHAR.search(subject):
        return "deny", (
            "Commit subject must be Japanese (repo convention): the first line has no "
            "Japanese character. Redraft the subject in Japanese and retry."
        )
    problem = _probe_subject_problem(subject)
    if problem:
        return "deny", problem
    if LEAKED_COMMAND_PREFIX.match(subject):
        return "deny", (
            "Commit subject opens with the commit command itself, so the -m argument picked up "
            "the front of the command while it was assembled. Re-issue the subject you drafted, "
            "without the command text. Compare the argument against the draft BEFORE running it "
            "-- once the commit exists, only its message can still be rewritten, and only by "
            "amending the commit this invocation made itself."
        )
    problem = _message_format_problem(message)
    if problem:
        return "deny", problem
    found = work_process_references(message)
    if found is None:
        return "deny", ("The hygiene hook that defines the relative-reference words could not be read, "
                        "so the message cannot be checked. Report this instead of retrying.")
    if found:
        return "deny", (
            "Commit message contains a work-process reference: {}. Rewrite the sentence that holds the "
            "word so that it stands on its own, then re-issue; do not merely delete the word or drop the "
            "body or the trailer to get past this."
        ).format(", ".join(found))
    return "pass", None


def _classify_amend(args, amend):
    """`git commit --amend` の検査。自分が作った直前のコミットの文面だけを書き換える形に限る。

    amend は許す条件の実測。None(実測を渡されていない)は許さない側へ落とす。
    """
    if len(args) != 3 or args[1] != "-m" or not args[2].strip():
        return "deny", AMEND_FORM_REASON
    if amend is None or None in amend:
        return "deny", AMEND_UNKNOWN_REASON
    if not amend.own_head:
        return "deny", AMEND_NOT_OWN_REASON
    if amend.published:
        return "deny", AMEND_PUBLISHED_REASON
    if not amend.index_clean:
        return "deny", AMEND_INDEX_REASON
    return _classify_message(args[2])


def _mentions_commit(command):
    """どんな形であれ git と commit が同居するか。"""
    return bool(GIT_WORD.search(command) and COMMIT_WORD.search(command))


def _bare_non_commit_git(command):
    """commit・config 以外の副コマンドを素の形で走らせる、1つだけの git の呼び出しか。"""
    if _has_shell_syntax(command):
        return False
    try:
        tokens = _tokens(command)
    except ValueError:
        return False
    if len(tokens) < 2 or not _is_plain_git(tokens[0]):
        return False
    if "(" in tokens or ")" in tokens:
        return False
    subcommand = tokens[1]
    if subcommand.startswith("-") or subcommand in {"commit", "config"}:
        return False
    return not any(_mentions_commit(arg) for arg in tokens[2:])


def _only_posts_issue(command):
    """文面がどんな語を含んでも git を実行しない、`gh issue` の単独の1コマンドか。フックを読めなければ偽。"""
    if not command.startswith("gh issue "):
        return False
    try:
        spec = importlib.util.spec_from_file_location("_issue", ISSUE_HOOK)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module.LITERAL_FORM.fullmatch(command) is not None
    except (OSError, AttributeError, ImportError, SyntaxError, ValueError):
        return False


def _from_commit_worker(data):
    """フック入力がコミットワーカーからの発火か。

    `agent_type` は `--agent` で始めたセッションの主スレッドにも入るので、サブエージェントかどうかは
    `agent_id` で見る。プラグイン名の接頭辞は剥がして比べる。
    """
    agent_id = data.get("agent_id") if isinstance(data, dict) else None
    agent_type = data.get("agent_type") if isinstance(data, dict) else None
    if not isinstance(agent_id, str) or not agent_id.strip():
        return False
    if not isinstance(agent_type, str):
        return False
    return agent_type.split(":")[-1] == WORKER


def classify(command, root=None, staged=None, worker=False, amend=None, base=None,
             foreign=False):
    """("deny", 理由) か ("pass", None) を返す。

    base はコマンドの相対パスの起点。None なら root を起点にする。
    foreign は git がプロジェクトと別のリポジトリで動くか。
    staged はインデックスの現在のステージ一覧。None なら共有インデックス検査を飛ばす。
    worker は呼び出し元がコミットワーカーか。既定の False は渡し忘れをコミットへ通さないため。
    amend は amend を許す条件の実測。既定の None は渡し忘れを amend へ通さないため。
    """
    if not isinstance(command, str) or not command.strip():
        return "pass", None
    if _only_posts_issue(command.strip()):
        return "pass", None
    if not worker and _mentions_commit(command) and not _bare_non_commit_git(command):
        return "deny", COMMIT_CALLER_DENY_REASON
    try:
        tokens = _tokens(command)
    except ValueError:
        if re.search(r"\bgit\b", command) and re.search(r"\breset\b", command):
            return "deny", (
                "git reset is denied; ask the user to add an allow rule if truly needed. Do not "
                "work around this by using a plumbing equivalent (update-ref, symbolic-ref, "
                "checkout-index, or editing .git/ directly) or any other command."
            )
        if re.search(r"\bgit\b", command) and TARGET_WORD.search(command):
            return "deny", "Unparseable git add/commit; retry with the regular form"
        return "pass", None

    segments = [_tokens(LEADING_KEYWORDS.sub("", part, count=1)) for part in SEGMENT.findall(command)]
    if any(map(_mentions_reset, [tokens, *segments])):
        return "deny", (
            "git reset is denied; ask the user to add an allow rule if truly needed. Do not work "
            "around this by using a plumbing equivalent (update-ref, symbolic-ref, checkout-index, "
            "or editing .git/ directly) or any other command."
        )

    if _mentions_repositioned_git(command, tokens):
        return "deny", (
            "Repositioned git (-C/--git-dir/--work-tree) is allowed only as one plain "
            "invocation -- no shell variables or expansion ($, backticks), no control operators, "
            "no wrapper -- whose subcommand is one of "
            + ", ".join(sorted(REPOSITION_READONLY))
            + " and which carries no external-helper option (--textconv, --filters, "
            "--open-files-in-pager, -O). Anything else is denied, read-only log/diff/show "
            "included: write the literal path instead of a variable, or read the files of that "
            "other repository directly. Do not work around this by cd-ing into that other "
            "repository (or any other method) to run the write command there instead -- run "
            "write commands only in THIS repository's cwd."
        )

    plain_target = (
        len(tokens) >= 2
        and _is_plain_git(tokens[0])
        and tokens[1] in {"add", "commit"}
    )
    if not plain_target:
        if any(map(_mentions_target, [tokens, *segments])):
            return "deny", NOT_PLAIN_REASON
        return "pass", None
    if _has_shell_syntax(command):
        # ANSI-C クォート($'...')はドル記号で deny され、外すとエスケープが文字列として残る。
        if "$'" in command:
            return "deny", (
                "ANSI-C quoting ($'...') is not allowed: the $ makes this an expansion. Pass the "
                "message in a plain single-quoted -m argument holding real line breaks. Do NOT fix "
                "this by deleting the $ and keeping the \\n escapes inside the quotes -- that "
                "commits the two characters as text."
            )
        return "deny", "Do not combine or expand git add/commit commands"

    if foreign:
        return "deny", NOT_PLAIN_REASON

    args = tokens[2:]
    root = root or os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()
    if tokens[1] == "commit":
        if not worker:
            return "deny", COMMIT_CALLER_DENY_REASON
        if args and args[0] == "--amend":
            return _classify_amend(args, amend)
        if not _safe_commit(args):
            return "deny", "Retry with git commit -m <message>"
        return _classify_message(args[1])
    base = base or root
    named = _safe_add(args, root, base)
    if named is None:
        gone = _staged_deletions(args, root, base)
        if gone:
            return "deny", (
                "Retry with git add -- <explicit-file>... without the paths whose deletion is "
                "already staged (git add cannot name a path the index no longer holds, and "
                "the staged deletion is committed as it is): " + ", ".join(gone)
            )
        return "deny", "Retry with git add -- <explicit-file>..."
    unnamed = _unnamed_staged(named, staged)
    if unnamed:
        return "deny", _shared_index_reason(unnamed)
    return "pass", None


def classify_powershell(command):
    """PowerShell ツールの発行に対する ("deny", 理由) か ("pass", None)。

    Bash 用の許可形はここでは通さない。整った形かを判定できないうえ、通す必要も無い。
    書き込みかどうかも見分けず、巻き込んだ読み取りは Bash ツールでの出し直しに任せる。
    """
    if not isinstance(command, str) or not command.strip():
        return "pass", None
    if GIT_WORD.search(command) and PS_WRITE_WORD.search(command):
        return "deny", PS_DENY_REASON
    return "pass", None


def main():
    if "--selftest" in sys.argv:
        selftest()
        return
    # ハーネスが渡す JSON は UTF-8。既定の符号化で読むと非ASCII が化けて素通りする。
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    try:
        data = json.load(sys.stdin)
    except (json.JSONDecodeError, EOFError, UnicodeDecodeError):
        return
    if not isinstance(data, dict):
        return
    tool = data.get("tool_name")
    if tool not in ("Bash", "PowerShell"):
        return
    tool_input = data.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if tool == "PowerShell":
        decision, reason = classify_powershell(command)
    else:
        root, base, foreign = _judged_place(data, command)
        worker = _from_commit_worker(data)
        could_be_add = isinstance(command, str) and "git" in command and "add" in command
        could_be_amend = worker and isinstance(command, str) and "--amend" in command
        decision, reason = classify(
            command, root, _staged_paths(root) if could_be_add else None, worker,
            _amend_state(root, data) if could_be_amend else None, base, foreign)
        if decision == "pass" and worker and _is_plain_commit(command):
            _record_head(root, data)
    if decision == "deny":
        print(json.dumps({
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": reason,
            }
        }))


def selftest():
    TRAILER = "Co-Authored-By: Claude Opus 5 <noreply@anthropic.com>"
    repo = fixture_repo()
    CaseGroup = namedtuple("CaseGroup", "why cases")
    case_groups = (
        CaseGroup("許可する形と、件名の言語による deny", [
            ("git add -- plugins/flow/hooks/guard-git-write.py", "pass"),
            ("git add plugins/flow/hooks/guard-git-write.py README.md", "deny"),
            ("git add -- plugins/flow/hooks", "deny"),
            ("git add -- plugins/flow/hooks/guard-git-write.py plugins/flow/hooks", "deny"),
            ("git add -- ../outside.py", "deny"),
            (f"git add -- {shlex.quote((repo / 'README.md').as_posix())}", "deny"),
            ("git add -- missing-file.py", "deny"),
            (f"git commit -m '件名\n\n本文 $5 `literal` > text\n\n{TRAILER}'", "pass"),
            (f"git commit -m 'it'\\''s 修正済み\n\n{TRAILER}'", "pass"),
            (f"git commit -m 'Add CHANGELOG validation\n\n{TRAILER}'", "deny"),
            (f"git commit -m 'English subject、with a stray comma\n\n日本語本文\n\n{TRAILER}'", "deny"),
        ]),
        CaseGroup("使い捨ての語だけの件名(コマンドの形を試すコミット)", [
            (f"git commit -m 'テスト行1\n\nテスト行2\n\n{TRAILER}'", "deny"),
            (f"git commit -m 'テスト\n\n{TRAILER}'", "deny"),
            (f"git commit -m 'ダミー2\n\n{TRAILER}'", "deny"),
            (f"git commit -m 'あああ\n\n{TRAILER}'", "deny"),
            (f"git commit -m '仮\n\n{TRAILER}'", "deny"),
            (f"git commit -m 'テストコミット\n\n{TRAILER}'", "deny"),
            (f"git commit -m '試行\n\n{TRAILER}'", "deny"),
            (f"git commit -m '試行コミットの禁止を追加\n\n{TRAILER}'", "pass"),
        ]),
        CaseGroup("コマンド自身の先頭が引数へ紛れ込んだ件名", [
            (f"git commit -m 'git試行コミットの禁止を追加\n\n{TRAILER}'", "deny"),
            (f"git commit -m 'git commit 疎化の区間分割を見直す\n\n{TRAILER}'", "deny"),
            (f"git commit -m '-m 疎化の区間分割を見直す\n\n{TRAILER}'", "deny"),
            (f"git commit -m 'git のフック設定を見直す\n\n{TRAILER}'", "pass"),
            (f"git commit -m 'front_stage のテスト分割を見直す\n\n{TRAILER}'", "pass"),
        ]),
        CaseGroup("トレーラの形が欠けた形", [
            ("git commit -m '件名\n\n本文\n\nCo-Authored-By: Claude <Opus 5> <noreply@anthropic.com>'", "deny"),
            ("git commit -m '件名\n\n本文\n\nCo-Authored-By: Claude Opus 5'", "deny"),
            ("git commit -m '件名\n\n本文\n\nCo-Authored-By: Opus 5 <noreply@anthropic.com>'", "deny"),
            ("git commit -m '件名\n\n本文\n\nCo-Authored-By: Claude   <noreply@anthropic.com>'", "deny"),
            ("git commit -m '件名\n\n本文\n\nCo-Authored-By: Claude Opus 5 (1M context) <noreply@anthropic.com>'", "pass"),
            (f"git commit -m '件名\n\n本文\n\n{TRAILER} '", "pass"),
            (f"git commit -m '件名 {TRAILER}'", "deny"),
            ("git commit -m '件名'", "deny"),
            (f"git commit -m '件名\n\n本文\n {TRAILER}'", "deny"),
            (f"git commit -m '件名\n\n{TRAILER}\n\n追記'", "deny"),
            (f"git commit -m '件名\n\n{TRAILER} 追記'", "deny"),
        ]),
        CaseGroup("行構造を表す改行エスケープだけを拒む", [
            (f"git commit -m '区切りは \\t 文字\n\n{TRAILER}'", "pass"),
            (f"git commit -m '改行を \\n で表す\n\n{TRAILER}'", "deny"),
        ]),
        CaseGroup("書式が固定された作業過程参照・相対参照が残るメッセージ", [
            (f"git commit -m 'Step 3 の検査を追加\n\n{TRAILER}'", "deny"),
            (f"git commit -m '検査を追加\n\nステップ2で決めた上限に合わせる\n\n{TRAILER}'", "deny"),
            (f"git commit -m '検査を追加\n\nラウンド2の指摘に対応する\n\n{TRAILER}'", "deny"),
            (f"git commit -m '検査を追加\n\n今回の変更で上限を外す\n\n{TRAILER}'", "deny"),
            (f"git commit -m '待機をバックグラウンドで回す\n\n{TRAILER}'", "pass"),
        ]),
        CaseGroup("許可しない add・commit の形", [
            ("git add", "deny"),
            ("git add -- 'src/[ab].py'", "deny"),
            ("git add -- :/", "deny"),
            ("git commit", "deny"),
            ("git commit -m ''", "deny"),
            ("git add a.py && git commit -m 'x'", "deny"),
            (f"git commit -m \"件名 $MESSAGE\n\n{TRAILER}\"", "deny"),
            ("git add a.py > staged.txt", "deny"),
            ("git -c user.name=x commit -m 'x'", "deny"),
            ("VAR=x git commit -m 'x'", "deny"),
            ("command git add a.py", "deny"),
            ("stdbuf git add -A", "deny"),
            ("git status\ngit add -- README.md", "deny"),
            ("for f in a.py\ndo git add $f\ndone", "deny"),
            ("xargs git commit -m 'x'", "deny"),
            ("git.exe commit -m 'x'", "deny"),
        ]),
        CaseGroup("git reset はどの形も deny する", [
            ("git reset", "deny"),
            ("git -c user.name=x reset --hard", "deny"),
            ("git \\\n  reset --hard", "deny"),
            ("/usr/bin/git reset --hard", "deny"),
            ("time git reset --hard", "deny"),
            ("VAR=x git reset", "deny"),
            ("cd repo && git reset --hard", "deny"),
            ("echo b\ngit reset --hard", "deny"),
            ("echo b;(git reset --hard)", "deny"),
            ("echo b |& git reset --hard", "deny"),
            ("{ git reset --hard; }", "deny"),
            ("echo `git reset --hard`", "deny"),
            ("if git reset --hard; then echo b; fi", "deny"),
            ("echo b\necho git reset", "pass"),
            ("echo 'b\ngit reset --hard'", "pass"),
            ("echo \"b\ngit reset --hard\"", "pass"),
            ("echo b \\\n  git reset", "pass"),
            ("echo git reset", "pass"),
        ]),
        CaseGroup("コメントの中の記号を、コマンドの区切りにも引用にも数えない", [
            ("# `git reset --hard`\necho b", "pass"),
            ("# don't\ngit reset --hard\n# don't", "deny"),
            ("echo b#'\ngit reset --hard\necho b#'", "pass"),
        ]),
        CaseGroup("別のリポジトリへ移した git の読み取り除外と、その境界", [
            ("cd /d && git -C /d/other-repo status --short", "deny"),
            ("git -C repo status", "pass"),
            ("git -C ../other-clone log --oneline -5", "deny"),
            ("git --git-dir=.git status", "pass"),
            ("git --work-tree /x status", "pass"),
            ("git -C repo", "deny"),
            ("git -C ../other grep --open-files-in-pager foo", "deny"),
            ("git -C ../other grep -Ovim foo", "deny"),
            ("git -C ../other grep --textconv foo", "deny"),
            ("git -C ../other cat-file --filters HEAD:a.py", "deny"),
            ("git -C ../other grep --filter=x foo", "deny"),
        ]),
        CaseGroup("シェルのキーワードと制御演算子の後ろに置いた呼び出し", [
            ("! git add a.py", "deny"),
            ("coproc git commit -m 'x'", "deny"),
            ("git -C ../other status\ngit -C ../other status", "deny"),
            ("( git -C ../other status )", "deny"),
            ("( git add a.py )", "deny"),
            ("git status & git commit -m 'x'", "deny"),
        ]),
        CaseGroup("ガードの対象外として素通りする形", [
            ("git log -C", "pass"),
            ("git -c user.name=x log", "pass"),
            ("git log commit", "pass"),
            ("echo git commit", "pass"),
            ("", "pass"),
        ]),
    )
    powershell_cases = (
        CaseGroup("PowerShell ツール: git と add/commit/reset が同居する形(言及だけでも deny)", [
            ("git add -- a.py", "deny"),
            ("git commit -m '件名'", "deny"),
            ("git reset --hard", "deny"),
            ("Write-Output 'git commit'", "deny"),
        ]),
        CaseGroup("PowerShell ツール: git と add/commit/reset が同居しない形", [
            ("git status --short", "pass"),
            ("Get-Date", "pass"),
            ("", "pass"),
        ]),
    )
    IndexCase = namedtuple("IndexCase", "why command staged expected")
    index_cases = [
        IndexCase("既にステージ済みのファイルの再 add", "git add -- README.md", ["README.md"], "pass"),
        IndexCase("別のセッションがステージした項目との衝突", "git add -- README.md", ["AGENTS.md"], "deny"),
        IndexCase("別のセッションがステージした項目との衝突", "git add -- README.md", ["README.md", "plugins/flow/.claude-plugin/plugin.json"], "deny"),
        IndexCase("commit はインデックス全体を取るので対象外", f"git commit -m '件名\n\n本文\n\n{TRAILER}'", ["AGENTS.md"], "pass"),
    ]
    OWN = AmendState(index_clean=True, own_head=True, published=False)
    AMEND = f"git commit --amend -m '件名を書き直す\n\n本文\n\n{TRAILER}'"
    AmendCase = namedtuple("AmendCase", "why command state expected")
    amend_cases = [
        AmendCase("自分が作った直前のコミットの文面を直す", AMEND, OWN, "pass"),
        AmendCase("HEAD が自分の作ったコミットでない",
                  AMEND, OWN._replace(own_head=False), "deny"),
        AmendCase("インデックスにステージがある",
                  AMEND, OWN._replace(index_clean=False), "deny"),
        AmendCase("HEAD が公開済み", AMEND, OWN._replace(published=True), "deny"),
        AmendCase("作業ツリーの状態を git が答えられない",
                  AMEND, OWN._replace(published=None), "deny"),
        AmendCase("実測を渡されていない発行", AMEND, None, "deny"),
        AmendCase("メッセージの検査は素の commit と同じ(件名が英語)",
                  f"git commit --amend -m 'Rewrite the subject\n\n{TRAILER}'", OWN, "deny"),
        AmendCase("エディタを開く amend", "git commit --amend", OWN, "deny"),
        AmendCase("--amend を -m の後ろへ置いた形",
                  f"git commit -m '件名を書き直す\n\n{TRAILER}' --amend", OWN, "deny"),
        AmendCase("ファイルを名指した amend",
                  f"git commit --amend -m '件名を書き直す\n\n{TRAILER}' -- a.py", OWN, "deny"),
        AmendCase("インデックスを取り込む amend",
                  f"git commit --amend -am '件名を書き直す\n\n{TRAILER}'", OWN, "deny"),
        AmendCase("他のコマンドと連結した amend",
                  f"git status && git commit --amend -m '件名を書き直す\n\n{TRAILER}'", OWN, "deny"),
    ]
    CallerCase = namedtuple("CallerCase", "why command data expected")
    COMMIT = f"git commit -m '件名を書く\n\n本文\n\n{TRAILER}'"
    caller_cases = [
        CallerCase("コミットワーカーからの commit",
                   COMMIT, {"agent_id": "a1", "agent_type": "flow:commit-worker"}, "pass"),
        CallerCase("プラグイン名を伴わないワーカー名",
                   COMMIT, {"agent_id": "a1", "agent_type": "commit-worker"}, "pass"),
        CallerCase("メインモデルからの commit(agent_id が無い)", COMMIT, {}, "deny"),
        CallerCase("他種のサブエージェントからの commit",
                   COMMIT, {"agent_id": "a1", "agent_type": "flow:opus-reviewer"}, "deny"),
        CallerCase("`--agent` セッションの主スレッド(agent_type だけ入る)",
                   COMMIT, {"agent_type": "flow:commit-worker"}, "deny"),
        CallerCase("agent_id が空文字",
                   COMMIT, {"agent_id": " ", "agent_type": "flow:commit-worker"}, "deny"),
        CallerCase("agent_id が文字列でない",
                   COMMIT, {"agent_id": 1, "agent_type": "flow:commit-worker"}, "deny"),
        CallerCase("agent_type が無い", COMMIT, {"agent_id": "a1"}, "deny"),
        CallerCase("イシューの文面の中の git の書き込み",
                   "gh issue create --title 'a' --body '`git commit -m x` は it'\\''s 止まる'", {}, "pass"),
        CallerCase("イシューの文面へ展開される commit",
                   "gh issue create --title 'a' --body \"$(git commit -m x)\"", {}, "deny"),
        CallerCase("イシューの投稿に改行で続く commit",
                   "gh issue create --title 'a' --body 'b'\ngit commit -m x", {}, "deny"),
        CallerCase("メインモデルが子シェルの内側へ隠した commit",
                   "bash -c \"git commit -m x\"", {}, "deny"),
        CallerCase("ワーカーが別のコマンドの次の行に書いた commit",
                   f"echo b\n{COMMIT}", {"agent_id": "a1", "agent_type": "flow:commit-worker"}, "deny"),
        CallerCase("ワーカーが子シェルの内側へ隠した commit(素の形の規律に委ねる)",
                   "bash -c \"git commit -m x\"",
                   {"agent_id": "a1", "agent_type": "flow:commit-worker"}, "pass"),
        CallerCase("メインモデルがパスに commit を含むファイルを add する",
                   "git add -- plugins/flow/skills/commit/SKILL.md", {}, "pass"),
        CallerCase("メインモデルが -c で commit の alias を定義して使う",
                   "git -c alias.ci=commit ci -m x", {}, "deny"),
        CallerCase("メインモデルが config で commit の alias を定義する",
                   "git config alias.ci commit", {}, "deny"),
        CallerCase("メインモデルが git に commit を起動させる引数",
                   "git rebase -x 'git commit -m x' HEAD~1", {}, "deny"),
        CallerCase("メインモデルが add の後ろへ連結した commit",
                   "git add -- README.md; git commit -m y", {}, "deny"),
    ]
    failures = []
    for group in case_groups:
        for command, expected in group.cases:
            actual, _ = classify(command, repo, worker=True)
            if actual != expected:
                failures.append((f"{group.why}: {command}", expected, actual))
    for group in powershell_cases:
        for command, expected in group.cases:
            actual, _ = classify_powershell(command)
            if actual != expected:
                failures.append((f"{group.why}: {command}", expected, actual))
    for case in index_cases:
        actual, _ = classify(case.command, repo, case.staged, worker=True)
        if actual != case.expected:
            failures.append((f"{case.why}: {case.command} [staged={case.staged}]",
                             case.expected, actual))
    for case in amend_cases:
        actual, _ = classify(case.command, repo, worker=True, amend=case.state)
        if actual != case.expected:
            failures.append((f"amend の検査 / {case.why}", case.expected, actual))
    for case in caller_cases:
        actual, _ = classify(case.command, repo, worker=_from_commit_worker(case.data))
        if actual != case.expected:
            failures.append((f"呼び出し元の検査 / {case.why}", case.expected, actual))
    _, reason = classify('git -C "$R" status', repo, worker=True)
    for word in ("$", "log/diff/show", "status"):
        if word not in reason:
            failures.append(('再配置の deny 文が条件を述べる: git -C "$R" status', word, "欠落"))
    _, reason = classify(f"git commit -m 'Step 3 の検査を追加\n\n改修後も同じ\n\n{TRAILER}'", repo, worker=True)
    for word in ("Step 3", "改修後"):
        if word not in reason:
            failures.append(("作業過程参照の deny 文が見つけた語を挙げる", word, "欠落"))
    if work_process_references("") != []:
        failures.append(("作業過程参照の無いメッセージは空の一覧", "[]", repr(work_process_references(""))))
    failures += staged_deletion_failures()
    failures += linked_worktree_failures()
    if not roundtrip_denies_main_thread():
        failures.append(("ハーネスと同じ形の起動でメインモデルの commit が deny されない",
                         "deny", "pass"))
    for payload in ([], {"tool_name": [1]},
                    {"tool_name": "Bash", "tool_input": [1]}):
        result = subprocess.run([sys.executable, __file__], input=json.dumps(payload).encode("utf-8"),
                                capture_output=True, check=False)
        if result.returncode or result.stdout.strip():
            failures.append((f"型の崩れた入力の往復: {payload}", "exit 0・無出力",
                             f"exit {result.returncode}"))
    if failures:
        for command, expected, actual in failures:
            print(f"FAIL expected={expected} actual={actual}: {command!r}")
        raise SystemExit(1)
    if not _tracked_file(repo, repo / "plugins/flow/tests/fixtures/日本語パス検査.txt"):
        print("FAIL 追跡下の非ASCIIパスがバイト比較で一致しない")
        raise SystemExit(1)
    total = (sum(len(group.cases) for group in case_groups + powershell_cases)
             + len(index_cases) + len(amend_cases) + len(caller_cases) + 1)
    print(f"ALL PASS ({total} cases + non-ASCII tracked-path check)")


def fixture_repo():
    import atexit
    import tempfile

    holder = tempfile.TemporaryDirectory()
    atexit.register(holder.cleanup)
    root = Path(holder.name)
    tracked = (
        "README.md", "AGENTS.md", "plugins/flow/hooks/guard-git-write.py",
        "plugins/flow/skills/commit/SKILL.md", "plugins/flow/tests/fixtures/日本語パス検査.txt",
    )
    for relative in tracked + ("src/[ab].py",):
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(root), "init", "-q"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(root), "add", "--", *tracked], check=True, capture_output=True)
    return root


def staged_deletion_failures():
    import tempfile

    failures = []
    with tempfile.TemporaryDirectory() as tmp:
        def git(*args):
            subprocess.run(
                ["git", "-C", tmp, "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                capture_output=True, check=True)

        git("init", "-q")
        Path(tmp, "gone.txt").write_text("x\n", encoding="utf-8")
        git("add", "--", "gone.txt")
        git("commit", "-q", "-m", "init")
        git("rm", "-q", "--", "gone.txt")
        decision, reason = classify("git add -- gone.txt", tmp, worker=True)
        if decision != "deny" or "gone.txt" not in reason or "staged" not in reason:
            failures.append(("削除済みパスを名指した add: git add -- gone.txt", "deny+パス名指し", reason))
        decision, reason = classify("git add -- nothere.txt", tmp, worker=True)
        if decision != "deny" or "already staged" in reason:
            failures.append(("追跡下に無いパスの add は削除の案内を出さない", "deny", reason))
    return failures


def linked_worktree_failures():
    import tempfile

    failures = []
    with tempfile.TemporaryDirectory() as tmp:
        main_tree, linked, other = (Path(tmp, name) for name in ("main", "linked", "other"))

        def git(tree, *args):
            subprocess.run(
                ["git", "-C", str(tree), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                capture_output=True, check=True)

        def reason(cwd, command, agent_id=None):
            data = {"tool_name": "Bash", "cwd": str(cwd), "session_id": "S1",
                    "tool_input": {"command": command}}
            if agent_id:
                data.update(agent_id=agent_id, agent_type=f"flow:{WORKER}")
            result = subprocess.run(
                [sys.executable, str(Path(__file__).resolve())], input=json.dumps(data).encode("utf-8"),
                cwd=main_tree, env={**os.environ, "CLAUDE_PROJECT_DIR": str(main_tree)},
                capture_output=True, check=False)
            if not result.stdout.strip():
                return None if result.returncode == 0 else f"exit {result.returncode}"
            return json.loads(result.stdout)["hookSpecificOutput"]["permissionDecisionReason"]

        def expect(why, want, got):
            if (got is not None) if want is None else (want not in (got or "")):
                failures.append((f"別の作業ツリーでの判定 / {why}", want or "pass", got or "pass"))

        for tree in (main_tree, other):
            tree.mkdir()
            git(tree, "init", "-q")
            git(tree, "commit", "-q", "--allow-empty", "-m", "init")
        git(main_tree, "worktree", "add", "-q", "--detach", str(linked))
        (linked / "sub").mkdir()
        for path in (linked / "new.txt", linked / "staged.txt", linked / "sub" / "deep.txt",
                     main_tree / "same.txt", other / "same.txt"):
            path.write_text("x\n", encoding="utf-8")

        expect("移った先にだけ在るファイルの add", None, reason(linked, "git add -- new.txt"))
        expect("移った先のサブディレクトリからの add", None, reason(linked / "sub", "git add -- deep.txt"))
        expect("プロジェクトにも同名のファイルが在る、別のリポジトリでの add", NOT_PLAIN_REASON,
               reason(other, "git add -- same.txt"))
        git(linked, "add", "--", "sub/deep.txt")
        expect("サブディレクトリから名指したステージ済みのファイル", None,
               reason(linked / "sub", "git add -- deep.txt"))
        git(linked, "add", "--", "staged.txt")
        (main_tree / "new.txt").write_text("x\n", encoding="utf-8")
        expect("移った先のインデックスに在る、名指ししていないファイル", "staged.txt",
               reason(linked, "git add -- new.txt"))

        agent = f"worktree-{Path(tmp).name}"
        message = "件名を書く\n\nCo-Authored-By: Claude Opus 5 <noreply@anthropic.com>"
        expect("移った先での commit", None, reason(linked, f"git commit -m '{message}'", agent))
        git(linked, "commit", "-q", "-m", "x")
        expect("移った先で自分が作ったコミットの amend", None,
               reason(linked, f"git commit --amend -m '{message}'", agent))
    return failures


def roundtrip_denies_main_thread():
    """ハーネスと同じ形(UTF-8 の JSON を標準入力へ)で起動して deny を確かめる。

    メインモデルからの発火は `agent_id` が入らないことで表す。
    """
    payload = json.dumps({
        "session_id": "S1", "transcript_path": "", "cwd": ".",
        "hook_event_name": "PreToolUse", "tool_name": "Bash",
        "tool_input": {"command": "git commit -m '件名を書く\n\n本文\n\n"
                                  "Co-Authored-By: Claude Opus 5 <noreply@anthropic.com>'"},
    }, ensure_ascii=False).encode("utf-8")
    result = subprocess.run(
        [sys.executable, __file__], input=payload, stdout=subprocess.PIPE, check=False)
    try:
        output = json.loads(result.stdout.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return False
    return output.get("hookSpecificOutput", {}).get("permissionDecision") == "deny"


if __name__ == "__main__":
    main()
