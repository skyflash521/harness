#!/usr/bin/env python3
"""PreToolUse フック: 審査を経ていない、harness リポジトリのイシューへの投稿を deny する。

通すのは、投稿するコマンドの全文が審査専用エージェントへの依頼の `<<<` と `>>>` の間に在り、その
エージェントの応答の末尾の申告が `未解決の指摘: 0件` のときだけである。依頼と応答は、ハーネスが
記録した転写から読む。別の審査専用エージェントが同じコマンドへ非0を申告していれば通さない。

使い方: Bash・PowerShell の PreToolUse フックとして登録する。--selftest で自己テスト。
--reviewed を付けると、同じ標準入力がこのフックの通す投稿か、決まった形の Status の変更のときだけ標準出力へ
reviewed と書く。guard の guard-gh-write.py が、確認を省いてよいかをこの形で尋ねる。
codex-flow.py と codex_issue.py は、宛先の判定とコマンドの検査を import して使う。
"""
import importlib.util
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPO = "skyflash521/harness"
REVIEWER = "publication-reviewer"
KIND_LABELS = {"bug", "enhancement"}
CLAUDE_CREDIT = "🤖 Generated with [Claude Code](https://claude.com/claude-code)"
CODEX_CREDIT = "🤖 Generated with [Codex](https://github.com/openai/codex)"
MAX_DEPTH = 3

POSTS = {"create", "new", "comment", "edit", "close", "reopen", "transfer", "delete", "lock", "unlock", "pin", "unpin"}
OPTIONS = {
    "create": ("--repo", "--title", "--body", "--label"),
    "comment": ("--repo", "--body"),
    "edit": ("--repo", "--title", "--body", "--add-label", "--remove-label"),
    "close": ("--repo", "--reason", "--comment", "--duplicate-of"),
    "reopen": ("--repo", "--comment"),
}
REQUIRED = {
    "create": ("--repo", "--title", "--body", "--label"),
    "comment": ("--repo", "--body"),
    "edit": ("--repo",),
    "close": ("--repo", "--reason", "--comment"),
    "reopen": ("--repo", "--comment"),
}
SWITCHES = {
    "-h", "--help", "-w", "--web", "-e", "--editor", "--edit-last", "--delete-last", "--create-if-none",
    "--yes", "--remove-milestone", "-i", "--include", "--paginate", "--silent", "--slurp", "--verbose",
}
CHANGE_DIRECTORY = {"cd", "chdir", "pushd", "set-location", "sl"}

LITERAL_FORM = re.compile(
    r"gh issue [a-z]+(?:[ \t]+(?:[\w./:=@,+-]+(?:'[^']*'(?:\\''[^']*')*)?|'[^']*'(?:\\''[^']*')*))*")
ISSUE_URL = re.compile(r"https?://[^/\s]+/([^/\s]+/[^/\s]+)/(?:issues|pull)/\d+.*")
API_ISSUE = re.compile(r".*\brepos/(\S+?)/issues(?:[/?].*)?|/?\$[^/]+(?:/(?:issues|\d|\$).*)?|/?repos/\$[^/]+|graphql")
SUBSTITUTION = re.compile(r"\$\((.*)\)", re.S)
REMOTE_NAME = re.compile(r"([^/:\\]+/[^/\\]+?)(?:\.git)?/?$")
ISSUE_MUTATION = re.compile(r"\bmutation\b.*(?:Issue|addComment|Labels)|\bquery=[$@]|--input\b", re.S)
BOARD_NUMBER = "1"
BOARD_ID = "PVT_kwHODMYMZM4BxnFH"
STATUS_FIELD = "PVTSSF_lAHODMYMZM4BxnFHzhvealk"
STATUSES = {"Todo": "f75ad846", "In Progress": "47fc9ee4"}
WORKING_MARK = re.compile(
    rf"gh project item-add {BOARD_NUMBER} --owner {REPO.split('/')[0]} --url https://github\.com/{re.escape(REPO)}/issues/\d+"
    r" --format json --jq \.id"
    rf"|gh project item-edit --id [\w-]+ --project-id {BOARD_ID} --field-id {STATUS_FIELD}"
    rf" --single-select-option-id (?:{'|'.join(STATUSES.values())})")
BLOCK = re.compile(r"^<<<\n(.*?)\n>>>[ \t]*$", re.M | re.S)

RULES = (
    f"規約は {(ROOT / 'docs' / 'criteria' / 'harness-issue.md').as_posix()}、"
    "手順は flow:harness-issue スキルにある。"
)


def load(folder, name):
    spec = importlib.util.spec_from_file_location("_" + name.replace("-", "_"), ROOT / folder / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def git(cwd, *args):
    try:
        result = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, check=False)
    except OSError:
        return ""
    return result.stdout.decode("utf-8", errors="replace").strip()


def remote_names(cwd):
    """作業ディレクトリのリポジトリの、リモートごとの「所有者/名前」。"""
    lines = git(cwd, "config", "--get-regexp", r"^remote\..*\.url$").splitlines()
    return [found[1].lower() for found in map(REMOTE_NAME.search, lines) if found]


def parsed(args):
    """gh の引数列を、(名前, 値) の列と位置引数の列に分ける。"""
    options, words, index = [], [], 0
    while index < len(args):
        arg = args[index]
        if not arg.startswith("-"):
            words.append(arg)
        elif arg in SWITCHES:
            options.append((arg, ""))
        else:
            name, attached, value = arg.partition("=")
            if not arg.startswith("--") and len(arg) > 2:
                name, attached, value = arg[:2], "=", arg[2:].removeprefix("=")
            if not attached:
                index += 1
                value = args[index] if index < len(args) else ""
            options.append((name, value))
        index += 1
    return options, words


def gh_calls(command, parser, depth=0):
    """コマンドが実行する gh の引数列と、移動先のディレクトリを返す。構文として読めなければ ValueError。"""
    calls, directories, segment = [], [], []
    for word, quoted in parser.words(command) + [("\n", False)]:
        if quoted and depth < MAX_DEPTH:
            for inner in SUBSTITUTION.findall(word):
                try:
                    found = gh_calls(inner, parser, depth + 1)
                except ValueError:
                    continue
                calls += found[0]
                directories += found[1]
        if quoted or word not in parser.OPERATORS:
            segment.append(word)
            continue
        for position in parser.command_positions(segment):
            args = segment[position:]
            name = parser.program(args[0])
            if name == "gh":
                calls.append(args[1:])
            elif name in CHANGE_DIRECTORY and len(args) > 1:
                directories.append(args[-1])
            elif name in parser.SHELLS and depth < MAX_DEPTH:
                for nested in parser.shell_commands(args):
                    found = gh_calls(nested, parser, depth + 1)
                    calls += found[0]
                    directories += found[1]
        segment = []
    return calls, directories


def posted_repo(args):
    """gh の引数列がイシューへ文面を書くなら、名指した宛先の列。書かないなら None。"""
    options, words = parsed(args)
    names = {name for name, _ in options}
    if names & {"-h", "--help"} or len(words) < 2:
        return None
    named = [value for name, value in options if name in ("-R", "--repo")]
    if words[0] == "issue" and words[1] in POSTS:
        named += [found[1] for found in map(ISSUE_URL.fullmatch, words[2:]) if found]
        return named + [name for name in words[3:4] if words[1] == "transfer" and is_harness(name)]
    if words[0] == "api":
        endpoint = API_ISSUE.fullmatch(words[1])
        method = [value.upper() for name, value in options if name in ("-X", "--method")]
        writes = (method[-1] not in ("GET", "HEAD") if method
                  else bool(names & {"-f", "-F", "--field", "--raw-field", "--input"}))
        if endpoint and writes and (words[1] != "graphql" or ISSUE_MUTATION.search(" ".join(args))):
            return [] if endpoint[1] in (None, "{owner}/{repo}", ":owner/:repo") else [endpoint[1]]
    return None


def is_harness(name):
    return re.fullmatch(r"(?:.*[/:])?" + re.escape(REPO) + r"(?:\.git)?/?", name, re.I) is not None


def local_path(word, cwd):
    drive = re.fullmatch(r"/([A-Za-z])(/.*)?", word) if sys.platform == "win32" else None
    return Path(cwd) / (f"{drive[1]}:{drive[2] or '/'}" if drive else os.path.expanduser(word))


def posts_to_harness(command, cwd):
    if re.search(r"\bgh\b", command) is None:
        return False
    parser = load("hooks", "codex-guard-git-write")
    text = f"GH_REPO={os.environ.get('GH_REPO', '')}\n" + load("hooks", "codex-flow").command_text(command, parser)
    mentioned = all(part in text.lower() for part in REPO.split("/"))
    try:
        calls, directories = gh_calls(text, parser)
    except ValueError:
        return re.search(r"\bgh(\.exe)?\s+(issue|api)\b", text) is not None and (mentioned or REPO in remote_names(cwd))
    for args in calls:
        named = posted_repo(args)
        if named is None:
            continue
        if any(map(is_harness, named)):
            return True
        if named and (mentioned or "$" not in "".join(named)):
            if mentioned and any("$" in name for name in named):
                return True
        elif re.search(r"=\s*['\"]?(?:[\w.:]*/)*" + re.escape(REPO), text, re.I):
            return True
        elif any(REPO in remote_names(local_path(word, cwd)) for word in [".", *directories]):
            return True
    return False


def form_problem(command, credit=CLAUDE_CREDIT):
    """審査した文字列がそのまま投稿される形か、文面の形が規約に合わなければ、その理由。"""
    if LITERAL_FORM.fullmatch(command.strip()) is None:
        return (
            "投稿は `gh issue` の単独の1コマンドだけにする。文面はシングルクォートで囲み、中のシングル"
            "クォートは `'\\''` と書く。変数・コマンド置換・パイプ・リダイレクト・行の継続を使わない。"
        )
    options, words = parsed(shlex.split(command)[2:])
    operation = words[0]
    if operation not in OPTIONS:
        return f"`gh issue {operation}` では投稿できない。使えるのは {'・'.join(OPTIONS)} だけである。"
    given = [name for name, _ in options]
    unknown = [name for name in given if name not in OPTIONS[operation]]
    if unknown:
        return (f"`gh issue {operation}` に {'・'.join(unknown)} は使えない。"
                f"使えるのは {'・'.join(OPTIONS[operation])} だけである。")
    lacking = [name for name in REQUIRED[operation] if name not in given]
    if lacking:
        return f"`gh issue {operation}` に {'・'.join(lacking)} が無い。"
    if operation == "create":
        labels = [label for name, value in options if name == "--label" for label in value.split(",")]
        if len(labels) != 1 or labels[0] not in KIND_LABELS:
            return "起票には `bug` と `enhancement` のどちらか1つだけを `--label` で付ける。"
    for name, value in options:
        if name in ("--body", "--comment") and value.rstrip().split("\n")[-1] != credit:
            return f"`{name}` の最後の行を `{credit}` だけにする。"
    return None


def leak_problem(command, cwd):
    """公開してはならない情報のうち、機械が確定できるものが在れば、その理由。"""
    text = re.sub(r"[\\/]+", "/", command).lower()

    def appears(value):
        return re.search(r"(?<![\w-])" + re.escape(value) + r"(?![\w-])", text, re.ASCII) is not None

    home = re.sub(r"^\w:", "", Path.home().as_posix()).lower()
    if home.count("/") > 1 and re.search(re.escape(home) + r"(?![\w-])", text, re.ASCII):
        return "ホームディレクトリの実パスが含まれている。汎用の例に置き換える。"
    email = git(cwd, "config", "user.email").lower()
    if email and appears(email):
        return "git に設定されたメールアドレスが含まれている。取り除く。"
    if any(name != REPO and appears(name) for name in remote_names(cwd)):
        return "作業中のリポジトリの名前が含まれている。取り除く。"
    return None


def normalized(text):
    return text.replace("\r\n", "\n").strip()


class Review:
    def __init__(self, names):
        self.names = names
        self.waiting = []
        self.counts = {}

    def ask(self, request, call):
        commands = [normalized(found) for found in BLOCK.findall(normalized(str(request or "")))]
        self.waiting.append([call, -1, *(commands or (self.waiting or [[]])[-1][2:])])
        self.counts = {text: count for text, count in self.counts.items()
                       if count or not any(text in asked for asked in self.waiting if asked[1] < 0)}

    def answer(self, count, call):
        """call は応えた依頼の id。None なら、未回答の依頼のうち最も古いものに応えたと数え、0件は、未回答の依頼が
        どれも同じコマンドを囲むときだけ記録する。同じ依頼への申告が重なれば、最も多い件数を採る。"""
        unanswered = [asked for asked in self.waiting if asked[1] < 0] or self.waiting[-1:]
        for ask in (unanswered[:1] if call is None else [asked for asked in self.waiting if asked[0] == call]):
            ask[1] = max(ask[1], count)
            last = {text: asked for asked in self.waiting for text in asked[2:] if asked[1] >= 0 or call and not ask[1]}
            if ask[1] or call or all(asked[2:] == ask[2:] for asked in unanswered):
                self.counts.update({text: ask[1] for text in ask[2:] if last[text] is ask or ask[1] and call is None})


def reviews(rows, module):
    declared_count = load("hooks", "guard-commit-gate").declared_count
    answers = {index: answer for index, *answer in module.handbacks(rows)}
    launched = iter(module.launches(rows))
    agents = []
    for index, row in enumerate(rows):
        for block in module.blocks_of(row):
            args = block.get("input") if isinstance(block.get("input"), dict) else {}
            if block.get("type") != "tool_use":
                continue
            if block.get("name") == "Agent":
                _, kind, names = next(launched)
                agents.append((str(kind).split(":")[-1], Review(names)))
                agents[-1][1].ask(args.get("prompt"), block.get("id"))
            elif block.get("name") == "SendMessage":
                addressed = [review for _, review in agents if args.get("to") in review.names]
                if addressed:
                    addressed[-1].ask(args.get("message"), block.get("id"))
        if index in answers:
            agent_id, text, notified = answers[index]
            for _, review in agents:
                if agent_id in review.names and declared_count(text) is not None:
                    review.answer(declared_count(text), notified)
    return [review for kind, review in agents if kind == REVIEWER]


def approval_problem(command, transcript_path):
    """審査を経ていなければ、その理由。"""
    module = load("scripts", "transcript")
    rows = module.rows_of(transcript_path)
    if rows is None:
        return "転写を読めず、審査を経たことを確かめられない。"
    command = normalized(command)
    found = reviews(rows, module)
    counts = [review.counts[command] for review in found if command in review.counts]
    if counts and all(count == 0 for count in counts):
        return None
    if any(counts):
        return (f"このコマンドへの審査の申告が未解決 {max(filter(None, counts))}件である。指摘を直した"
                "コマンドか、直さない根拠を、同じ審査専用エージェントへ送って審査を続ける。")
    if any(command in commands for review in found for commands in review.waiting):
        return ("このコマンドへの審査の申告がまだ届いていない。応答を待つ。応答が届いた後もこの理由で"
                "止まるなら、同じ審査専用エージェントへ、申告をもう一度求める。")
    return (
        f"このコマンドは審査を経ていない。コマンドの全文を `<<<` の行と `>>>` の行で挟んで {REVIEWER} へ"
        "渡し、末尾の申告が `未解決の指摘: 0件` になってから、審査したコマンドをそのまま実行する。"
    )


def marks_working(data):
    tool_input = data.get("tool_input") if isinstance(data, dict) else None
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    return isinstance(command, str) and WORKING_MARK.fullmatch(command.strip()) is not None


def posting(data):
    """harness のイシューへの投稿なら (コマンド, 作業ディレクトリ)。違えば None。"""
    if not isinstance(data, dict) or data.get("tool_name") not in ("Bash", "PowerShell"):
        return None
    tool_input = data.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    cwd = data.get("cwd") if isinstance(data.get("cwd"), str) else os.getcwd()
    return (command, cwd) if isinstance(command, str) and posts_to_harness(command, cwd) else None


def decide(data):
    """deny する理由を返す。対象でなければ None。"""
    found = posting(data)
    if found is None:
        return None
    command, cwd = found
    if data["tool_name"] == "PowerShell":
        reason = "投稿は Bash ツールで実行する。"
    else:
        reason = (form_problem(command) or leak_problem(command, cwd)
                  or approval_problem(command, data.get("transcript_path")))
    return f"[guard-harness-issue] {reason}{RULES}" if reason else None


def main():
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    try:
        data = json.load(sys.stdin)
    except (json.JSONDecodeError, EOFError, UnicodeDecodeError):
        return
    reason = decide(data)
    if "--reviewed" in sys.argv:
        if marks_working(data) or (reason is None and posting(data)):
            print("reviewed")
    elif reason:
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }}))


CREATE = (f"gh issue create --repo {REPO} --label bug --title 'flow: 止まらない' "
          f"--body '## 起きたこと\n\n`it'\\''s` を \"止めない\" $(x)\n\n{CLAUDE_CREDIT}'")
CLOSE = (f"gh issue close 3 --repo {REPO} --reason 'not planned' "
         f"--comment '述べたとおりの動作である\n\n{CLAUDE_CREDIT}'")

MARK = (f"gh project item-edit --id PVTI_a-1 --project-id {BOARD_ID} --field-id {STATUS_FIELD} "
        f"--single-select-option-id {STATUSES['In Progress']}")
ON_BOARD = (f"gh project item-add {BOARD_NUMBER} --owner skyflash521 --url https://github.com/{REPO}/issues/3 "
            "--format json --jq .id")


def shell(command, cwd, tool="Bash", transcript_path=None):
    return {"tool_name": tool, "cwd": str(cwd), "transcript_path": transcript_path,
            "tool_input": {"command": command}}


def fence(*commands):
    return "審査せよ。\n" + "\n".join(f"<<<\n{command}\n>>>" for command in commands)


def use(tool, args, call):
    return {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": call, "name": tool, "input": args}]}}


def started(name, request, kind="flow:" + REVIEWER, agent_id=None):
    return [use("Agent", {"subagent_type": kind, "name": name, "prompt": request}, name),
            {"type": "user", "toolUseResult": {"status": "async_launched", "agentId": agent_id or "id-" + name},
             "message": {"content": [{"type": "tool_result", "tool_use_id": name}]}}]


def sent(name, message):
    return [use("SendMessage", {"to": name, "message": message}, "to-" + name)]


def replied(name, text):
    return [{"type": "user", "isMeta": True, "origin": {
        "kind": "peer", "from": name, "senderTaskId": "id-" + name, "handback": True,
        "handbackReportText": text}, "message": {"content": text}}]


def notified(name, text, call):
    return [{"type": "user", "origin": {"kind": "task-notification"}, "message": {"content": (
        f"<task-notification>\n<task-id>id-{name}</task-id>\n<tool-use-id>{call}</tool-use-id>\n"
        "<status>completed</status>\n"
        f"<summary>終了</summary>\n<result>{text}</result>\n</task-notification>")}}]


def said(text):
    return [{"type": "user", "message": {"content": text}}]


def selftest():
    import tempfile

    isolated = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GH_REPO": ""}
    saved = {name: os.environ.get(name) for name in isolated}
    os.environ.update(isolated)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            return run_selftest(Path(tmp))
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def run_selftest(tmp):
    failures, cases = [], 0

    def check(label, actual, expected):
        nonlocal cases
        cases += 1
        if actual != expected:
            failures.append(f"{label}: {actual!r} != {expected!r}")

    adopter, harness = tmp / "adopter", tmp / "harness"
    for path, url in ((adopter, "https://github.com/acme/secret-app.git"),
                      (harness, f"git@alias.github.com:{REPO}.git")):
        path.mkdir()
        git(path, "init", "-q")
        git(path, "config", "user.email", "dev@example.com")
        git(path, "remote", "add", "origin", url)

    for label, command, cwd, expected in (
        ("宛先を名指す起票", CREATE, adopter, True),
        ("短いオプションで名指す起票", f'gh issue create -R {REPO} -t a -b "b"', adopter, True),
        ("宛先を付けたオプション", f"gh issue create --repo=https://github.com/{REPO} -t a", adopter, True),
        ("宛先を URL で名指すコメント", f"gh issue comment https://github.com/{REPO}/issues/3 -b a", adopter, True),
        ("宛先を環境変数で名指す起票", f"GH_REPO={REPO} gh issue create -t a -b b", adopter, True),
        ("変数を介した宛先", f'R={REPO}; gh issue create -R "$R" -t a -b b', adopter, True),
        ("PowerShell の変数へ受ける起票", f"$url = gh issue create -R {REPO} -t a -b b", adopter, True),
        ("PowerShell の環境変数で名指す起票", f"$env:GH_REPO = '{REPO}'; gh issue create -t a -b b", adopter, True),
        ("harness の作業ディレクトリでの GraphQL の起票",
         "gh api graphql -f query='mutation { createIssue(input: {title: \"a\"}) { clientMutationId } }'", harness, True),
        ("GraphQL の文面を変数から渡す", "gh api graphql -f query=\"$query\"", harness, True),
        ("GraphQL の文面をファイルから渡す", "gh api graphql -F query=@a.graphql", harness, True),
        ("GraphQL の要求をファイルから渡す", "gh api graphql --input a.json", harness, True),
        ("オプションごとに行を継続した起票", f"gh issue create \\\n  --repo {REPO} \\\n  --title a", adopter, True),
        ("PowerShell で行を継続した起票", f"gh issue create `\n  --repo {REPO} `\n  --title a", adopter, True),
        ("harness の作業ディレクトリでの GraphQL の読み取り",
         "gh api graphql -f query='query { viewer { login } }'", harness, False),
        ("引用符と波括弧で変数を介した宛先", f'R="{REPO}"; gh issue create -R "${{R}}" -t a -b b', adopter, True),
        ("所有者と名前を別の変数にした宛先",
         'O={}; N={}\ngh api "repos/$O/$N/issues" -f title=a'.format(*REPO.split("/")), adopter, True),
        ("宛先に使った後で別の値を入れた変数",
         f'R={REPO}\ngh issue comment 3 -R "$R" -b a\nR=acme/app\ngh issue list -R "$R"', adopter, True),
        ("変数から組み立てた API の経路",
         f'R={REPO}\nP="repos/$R/issues/3/comments"\ngh api "$P" -f body=a', adopter, True),
        ("経路の前半を変数にした API", f'B=repos/{REPO}\ngh api "$B/issues/3/comments" -f body=a', adopter, True),
        ("繰り返しの変数で渡す宛先", f'for R in acme/app {REPO}; do gh issue comment 3 -R "$R" -b a; done', adopter, True),
        ("harness の作業ディレクトリで、値を読めない変数を宛先にする",
         'R=$(gh repo view --json nameWithOwner --jq .nameWithOwner); gh issue comment 3 -R "$R" -b a', harness, True),
        ("API の経路の一部を変数で渡す", f'R={REPO}\ngh api "repos/$R/issues/3/comments" -f body=a', adopter, True),
        ("API の経路の全部を変数で渡す", f'P=repos/{REPO}/issues\ngh api "$P" -f title=a', adopter, True),
        ("PowerShell の変数で渡す API の経路",
         f"$repo = '{REPO}'\ngh api \"repos/$repo/issues\" -f title=a", adopter, True),
        ("イシューの URL を変数で渡すコメント",
         f'url=https://github.com/{REPO}/issues/3; gh issue comment "$url" -b a', adopter, True),
        ("一覧の経路を変数で渡す、番号の続く API",
         f'issues=repos/{REPO}/issues\ngh api "$issues/3/comments" -f body=a', adopter, True),
        ("経路の後半を変数で渡す API", f'P={REPO}/issues\ngh api "/repos/$P" -f title=a', adopter, True),
        ("別々の変数にした宛先の、イシューでない API の経路",
         'gh api "repos/$OWNER/$NAME/pulls/3/comments" -f body=a', harness, False),
        ("別のリポジトリを入れた変数", 'R=acme/secret-app; gh issue close 3 -R "$R"', adopter, False),
        ("別のリポジトリの変数で渡す API の経路", 'R=acme/app; gh api "repos/$R/issues" -f title=a', adopter, False),
        ("イシューでない API の経路", f'gh api "repos/{REPO}/pulls/$N/comments" -f body=a', harness, False),
        ("harness への移送", f"gh issue transfer 3 {REPO}", adopter, True),
        ("harness からの移送", "gh issue transfer 3 other/repo", harness, True),
        ("別のリポジトリの間の移送", "gh issue transfer 3 other/repo", adopter, False),
        ("環境変数を取り除いて起動するコメント",
         f"env -u GH_TOKEN gh issue comment 3 -R {REPO} -b a", adopter, True),
        ("展開されるヒアドキュメントの中のコマンド置換での起票",
         f"cat <<EOF\nit's (a: $(gh issue create -R {REPO} \\\n  -t 'a (b)' -b c)\nEOF", adopter, True),
        ("置換の中の、展開されるヒアドキュメントの中のコマンド置換での起票",
         f'gh pr create --body "$(cat <<EOF\n1) $(gh issue create -R {REPO} -t a)\nEOF\n)"', adopter, True),
        ("展開されるヒアドキュメントの中の打ち消したコマンド置換",
         f"cat <<EOF\n\\$(gh issue create -R {REPO} -t a)\nEOF", adopter, False),
        ("展開されないヒアドキュメントの中のコマンド置換",
         f"cat <<'EOF'\n$(gh issue create -R {REPO} -t a)\nEOF", adopter, False),
        ("イシューのロック", f"gh issue lock 3 -R {REPO}", adopter, True),
        ("イシューの削除", f"gh issue delete 3 -R {REPO} --yes", adopter, True),
        ("バッククォートのコマンド置換の中の起票", f"url=`gh issue create -R {REPO} -t a -b b`", adopter, True),
        ("引用符の中のバッククォートのコマンド置換の中の起票",
         f'url="`gh issue create -R {REPO} -t a -b b`"', adopter, True),
        ("単引用符の文面で起票の形に触れる", f"gh issue create -R acme/app -t a -b '`gh issue close 3 -R {REPO}`'", adopter, False),
        ("打ち消したバッククォートの文面で起票の形に触れる",
         f'gh issue create -R acme/app -t a -b "\\`gh issue close -R {REPO} 3\\`"', adopter, False),
        ("コマンド置換で終わる行の次の起票", f"echo `date`\ngh issue create -R {REPO} -t a", adopter, True),
        ("末尾が区切り文字のパスを含む文面", f"gh api repos/{REPO}/issues -f body='C:\\work\\'", adopter, True),
        ("API での起票", f"gh api repos/{REPO}/issues -f title=a", adopter, True),
        ("API でのコメントの編集", f"gh api -X PATCH repos/{REPO}/issues/comments/1 -f body=a", adopter, True),
        ("代入の中の起票", f'URL="$(gh issue create --repo {REPO} -t a -b b)"', adopter, True),
        ("入れ子のシェル", f'bash -c "gh issue close 3 -R {REPO}"', adopter, True),
        ("ANSI-C 引用の文面", f"gh issue create -R {REPO} -b $'it\\'s'", adopter, True),
        ("PowerShell の、末尾が区切り文字のパスの文面", f'gh issue create -b "C:\\work\\" -R {REPO}', adopter, True),
        ("二重引用符の中のコマンド置換に、二重引用符の題名",
         f'url="$(gh issue create -t "a (b) c" -R {REPO})"', adopter, True),
        ("PowerShell の型付きの変数へ受ける起票", f"[string]$url=gh issue create -R {REPO} -t a", adopter, True),
        ("PowerShell のブロックの中の操作", f"1..3 | % {{gh issue close $_ -R {REPO}}}", adopter, True),
        ("引用符を1つだけ含むコメントの次の行の、環境変数で名指すコメント",
         f"# Don't close\nexport GH_REPO={REPO}\ngh issue comment 3 -b a", adopter, True),
        ("引用符を1つだけ含むコメントの次の行の API",
         f"# Don't close\ngh api repos/{REPO}/issues/3/comments -f body=a", adopter, True),
        ("構文として読めない、環境変数で名指す起票", f"GH_REPO={REPO} gh issue create -b 'a", adopter, True),
        ("構文として読めない API での起票", f"gh api repos/{REPO}/issues -f title='a", adopter, True),
        ("構文として読めない、別のリポジトリへの起票", "gh issue create -R acme/app -b 'a", adopter, False),
        ("ヒアドキュメントの文面で harness に触れるだけのコメント",
         f"gh issue comment 5 --body \"$(cat <<'EOF'\n1) \"a\n(b https://github.com/{REPO}/issues/3\nEOF\n)\"",
         adopter, False),
        ("構文として読めない起票", f"gh issue create -R {REPO} -b 'a", adopter, True),
        ("リモートが harness の作業ディレクトリ", "gh issue close 3", harness, True),
        ("リモートが harness のディレクトリへ移ってからの操作",
         f"cd '{harness.as_posix()}' && gh issue close 3", adopter, True),
        ("harness の作業ディレクトリでの API", "gh api repos/{owner}/{repo}/issues -f title=a", harness, True),
        ("リモートが別のリポジトリ", "gh issue close 3", adopter, False),
        ("別のリポジトリの名指し", "gh issue close 3 -R acme/secret-app", harness, False),
        ("文面で harness に触れるだけの起票",
         f"gh issue create -R acme/secret-app -t a -b '{REPO} の3番'", harness, False),
        ("イシューの一覧", f"gh issue list --repo {REPO} --state all", adopter, False),
        ("API での読み取り", f"gh api -X GET repos/{REPO}/issues -f state=all", adopter, False),
        ("使い方の表示", f"gh issue create --repo {REPO} --help", adopter, False),
        ("ヒアドキュメントの本文", f"cat > a.md <<'EOF'\ngh issue create -R {REPO}\nEOF", adopter, False),
        ("コミットメッセージの文中", 'git commit -m "gh issue create を足す"', harness, False),
    ):
        check(label, posts_to_harness(command, cwd), expected)
    os.environ["GH_REPO"] = REPO
    check("引き継いだ環境変数が harness を指す", posts_to_harness("gh issue close 3", adopter), True)
    check("引き継いだ環境変数を宛先に書く", posts_to_harness('gh issue close 3 -R "$GH_REPO"', adopter), True)
    check("引き継いだ環境変数を API の経路に書く",
          posts_to_harness('gh api "repos/$GH_REPO/issues" -f title=a', adopter), True)
    check("引き継いだ環境変数が harness を指す、PowerShell のパスのコメント",
          posts_to_harness('gh issue comment 3 -b "C:\\work\\"', adopter), True)
    check("引き継いだ環境変数が harness を指す、ANSI-C 引用のコメント",
          posts_to_harness("gh issue comment 3 -b $'it\\'s'", adopter), True)
    os.environ["GH_REPO"] = "github.com/" + REPO
    check("引き継いだ環境変数がホスト名を伴う", posts_to_harness("gh issue close 3", adopter), True)
    del os.environ["GH_REPO"]

    head = f"gh issue create --repo {REPO}"
    for label, command, needle in (
        ("規約どおりの起票", CREATE, None),
        ("規約どおりのクローズ", CLOSE, None),
        ("ラベルの付け替え", f"gh issue edit 3 --repo {REPO} --add-label bug --remove-label enhancement", None),
        ("ダブルクォートの文面", f'{head} --label bug --title a --body "$(cat a.md)"', "シングルクォート"),
        ("別のコマンドの連結", CLOSE + " && echo done", "単独"),
        ("改行で続く別のコマンド", CLOSE + "\necho done", "単独"),
        ("ファイルから読む本文", f"{head} --label bug --title a --body-file a.md", "--body-file"),
        ("文面を伴う操作のうち定めの無いもの", f"gh issue transfer 3 {REPO}", "transfer"),
        ("宛先の無いコメント", "gh issue comment 3 --body a", "--repo"),
        ("理由の無いクローズ", f"gh issue close 3 --repo {REPO} --comment a", "--reason"),
        ("ラベルの無い起票", f"{head} --title a --body b", "--label"),
        ("ラベルが2つの起票", f"{head} --label bug,enhancement --title a --body b", "どちらか1つ"),
        ("作成元の行の無い起票", CREATE.replace(CLAUDE_CREDIT, ""), "最後の行"),
        ("作成元の行の後に文が続くクローズ", CLOSE.replace(CLAUDE_CREDIT, CLAUDE_CREDIT + "\n以上"), "最後の行"),
        ("別の実行元を名乗る起票", CREATE.replace(CLAUDE_CREDIT, CODEX_CREDIT), "最後の行"),
        ("種別でないラベルの起票", f"{head} --label question --title a --body b", "どちらか1つ"),
    ):
        reason = form_problem(command)
        check(label, reason if needle is None else needle in (reason or ""), None if needle is None else True)

    check("Codex を作成元とする起票",
          form_problem(CREATE.replace(CLAUDE_CREDIT, CODEX_CREDIT), CODEX_CREDIT), None)
    criteria = (ROOT / "docs" / "criteria" / "harness-issue.md").read_text(encoding="utf-8")
    for credit in (CLAUDE_CREDIT, CODEX_CREDIT):
        check("規約が定める作成元の行: " + credit, f"`{credit}`\n" in criteria, True)

    home = Path.home()
    for label, text, found in (
        ("区切りを変えたホームディレクトリ", re.sub(r"^\w:", "", home.as_posix()).replace("/", "\\") + "\\a",
         len(home.parts) > 2),
        ("日本語が続くホームディレクトリ", home.as_posix() + "の下", len(home.parts) > 2),
        ("設定されたメールアドレス", "Dev@example.com", True),
        ("日本語が続くメールアドレス", "宛先はdev@example.comである", True),
        ("作業中のリポジトリの名前", "github.com/acme/secret-app/issues/1", True),
        ("日本語が続くリポジトリの名前", "acme/secret-appのコード", True),
        ("名前の一部だけの一致", "acme/secret-application", False),
        ("公開してよい文面", f"{REPO} の plugins/flow/hooks", False),
    ):
        check(label, leak_problem(f"gh issue comment 3 --body '{text}'", adopter) is not None, found)

    ok, bad = "指摘は無い。\n\n未解決の指摘: 0件\n\n実行モデル: Opus", "直す。\n\n未解決の指摘: 2件\n結末: 継続"
    asked = started("r", fence(CREATE))
    for label, rows, needle in (
        ("審査した", asked + replied("r", ok), None),
        ("1回の依頼で審査した複数のコマンドの1つ", started("r", fence(CLOSE, CREATE)) + replied("r", ok), None),
        ("継続した依頼で審査した",
         started("r", fence(CLOSE)) + replied("r", bad) + sent("r", fence(CREATE)) + replied("r", ok), None),
        ("根拠だけを送り、同じコマンドの指摘が解けた",
         asked + replied("r", bad) + sent("r", "根拠を示す") + replied("r", ok), None),
        ("根拠を送って指摘が解けた後に、前の依頼への指摘が終了通知で重ねて届いた",
         asked + replied("r", bad) + sent("r", "根拠を示す") + replied("r", ok) + notified("r", bad, "r"), None),
        ("agentId で継続した", asked + replied("r", bad) + sent("id-r", "根拠") + replied("r", ok), None),
        ("審査していない", said("起票しろ"), "審査を経ていない"),
        ("指摘が残る", asked + replied("r", bad), "未解決 2件"),
        ("申告の無い応答", asked + replied("r", "指摘は無い。"), "届いていない"),
        ("申告の無い応答に続けて、申告が届いた", asked + replied("r", "調べている。") + replied("r", ok), None),
        ("申告の無い応答に続けて、申告が終了通知で届いた",
         asked + replied("r", "調べている。") + notified("r", ok, "r"), None),
        ("2つの依頼の後に、申告の無い応答と、どちらへのものかが定まらない申告が届いた",
         started("r", fence(CLOSE)) + sent("r", fence(CREATE)) + replied("r", "調べている。") + replied("r", ok),
         "届いていない"),
        ("0件の申告に続けて、指摘が届いた", asked + replied("r", ok) + replied("r", bad), "未解決 2件"),
        ("0件の申告に続けて、指摘が終了通知で届いた", asked + replied("r", ok) + notified("r", bad, "r"), "未解決 2件"),
        ("0件の申告に続けて指摘が届いた後に、0件の申告が終了通知で重ねて届いた",
         asked + replied("r", ok) + replied("r", bad) + notified("r", ok, "r"), "未解決 2件"),
        ("0件の申告と id の無い終了通知に続けて、指摘が届いた",
         asked + replied("r", ok) + notified("r", ok, "") + replied("r", bad), "未解決 2件"),
        ("コマンドを囲まない依頼への申告に続けて、審査した",
         started("r", "待て") + replied("r", ok) + sent("r", fence(CREATE)) + replied("r", ok), None),
        ("別のコマンドを加えて依頼し直した後に、前の依頼への0件が届いた",
         started("r", fence(CLOSE)) + sent("r", fence(CLOSE, CREATE)) + replied("r", ok), "届いていない"),
        ("別のコマンドを加えて依頼し直した後に、どちらの依頼への0件も届いた",
         started("r", fence(CLOSE)) + sent("r", fence(CLOSE, CREATE)) + replied("r", ok) + replied("r", ok), None),
        ("1回の応答が2つの依頼に応えた後に、申告をもう一度求めた",
         started("r", fence(CLOSE)) + sent("r", fence(CREATE)) + replied("r", ok) + sent("r", "申告せよ") + replied("r", ok),
         None),
        ("別のコマンドを加えた依頼への指摘の後に、前の依頼への0件が終了通知で届いた",
         asked + sent("r", fence(CLOSE, CREATE)) + notified("r", bad, "to-r") + notified("r", ok, "r"), "未解決 2件"),
        ("応答を待っている", asked, "届いていない"),
        ("後の回で指摘が戻った",
         asked + replied("r", ok) + sent("r", "もう一度") + replied("r", bad), "未解決 2件"),
        ("別の文面だけに指摘が残る",
         asked + replied("r", ok) + started("s", fence(CLOSE)) + replied("s", bad), None),
        ("審査したのが別の文面", started("r", fence(CREATE.replace("止まらない", "止まる"))) + replied("r", ok),
         "審査を経ていない"),
        ("囲まずに渡した", started("r", CREATE) + replied("r", ok), "審査を経ていない"),
        ("別の審査役を立て直して0件を得た",
         asked + replied("r", bad) + started("s", fence(CREATE)) + replied("s", ok), "未解決 2件"),
        ("審査専用でないエージェントの申告",
         started("r", fence(CREATE), kind="general-purpose") + replied("r", ok), "審査を経ていない"),
        ("終了通知で届いた申告", asked + notified("r", ok, "r"), None),
        ("継続した依頼への申告が終了通知で届いた",
         asked + notified("r", bad, "r") + sent("id-r", "根拠") + notified("r", ok, "to-id-r"), None),
        ("別の行で届いた応答の終了通知", asked + replied("r", ok) + notified("r", "届けた。", "r"), None),
        ("前の応答の終了通知が、次の依頼の後に届いた",
         started("r", fence(CLOSE)) + replied("r", ok) + sent("r", fence(CREATE)) + notified("r", ok, "r"),
         "届いていない"),
        ("0件の後に同じコマンドの再審査を依頼した", asked + replied("r", ok) + sent("r", fence(CREATE)), "届いていない"),
        ("申告の無い応答の後に、別の審査役が0件を申告した",
         asked + replied("r", "指摘は無い。") + started("s", fence(CREATE)) + replied("s", ok), None),
        ("終了通知に id が無い", asked + notified("r", ok, ""), "届いていない"),
        ("同じコマンドを再依頼した後に、前の依頼への0件が届いた",
         asked + sent("r", fence(CREATE)) + notified("r", ok, "r"), "届いていない"),
        ("同じコマンドを再依頼した後に、どちらへのものかを示さない0件が届いた",
         asked + sent("r", fence(CREATE)) + replied("r", ok), None),
        ("別のコマンドを再依頼して0件を得た後の依頼に、再依頼への0件が届いた",
         started("r", fence(CLOSE)) + sent("r", fence(CLOSE)) + replied("r", ok) + sent("id-r", fence(CREATE))
         + replied("r", ok), "届いていない"),
        ("再依頼して0件を得た後に別のコマンドを依頼し、再依頼への指摘が届いた",
         asked + sent("r", fence(CREATE)) + replied("r", ok) + sent("id-r", fence(CLOSE)) + replied("r", bad),
         "未解決 2件"),
        ("再依頼して得た0件が終了通知でも届いた後に別のコマンドを依頼し、再依頼への指摘が届いた",
         asked + sent("r", fence(CREATE)) + replied("r", ok) + notified("r", ok, "r") + sent("id-r", fence(CLOSE))
         + replied("r", bad), "未解決 2件"),
        ("再依頼して0件を得た後に別のコマンドを依頼し、再依頼への指摘を含む終了通知が届いた",
         asked + sent("r", fence(CREATE)) + replied("r", ok) + sent("id-r", fence(CLOSE)) + notified("r", bad, "to-id-r"),
         "届いていない"),
        ("再依頼への0件が終了通知で届いた後に、どちらへのものかを示さない指摘が届いた",
         asked + sent("r", fence(CREATE)) + notified("r", ok, "to-r") + replied("r", bad), "未解決 2件"),
        ("再依頼への指摘の後に、前の依頼への0件が届いた",
         asked + sent("r", fence(CREATE)) + notified("r", bad, "to-r") + notified("r", ok, "r"), "未解決 2件"),
        ("2つの依頼への申告が、それぞれの終了通知で届いた",
         started("r", fence(CLOSE)) + sent("r", fence(CREATE)) + notified("r", bad, "r") + notified("r", ok, "to-r"), None),
        ("次の依頼の後に、前の依頼への申告が終了通知で届いた",
         asked + sent("r", fence(CLOSE)) + notified("r", ok, "r") + notified("r", ok, "to-r"), None),
        ("次の依頼の後に終了通知で届いた指摘を、別の審査役の0件が消さない",
         asked + sent("r", fence(CLOSE)) + notified("r", bad, "r") + started("s", fence(CREATE)) + replied("s", ok),
         "未解決 2件"),
        ("指摘を残した審査役が申告せずに応答した後、別の審査役が0件を申告した",
         asked + replied("r", bad) + sent("r", "根拠") + replied("r", "読んだ。") + started("s", fence(CREATE))
         + replied("s", ok), "未解決 2件"),
        ("件数を否定する申告", asked + replied("r", "未解決の指摘: 0件とは申告できない。"), "届いていない"),
        ("引用した申告", asked + replied("r", "申告できない。\n\n> 未解決の指摘: 0件"), "届いていない"),
        ("ユーザーの発言に在る申告", asked + said('<agent-message from="r">\n' + ok), "届いていない"),
        ("前の依頼への応答が、次の依頼の後に届いた",
         started("r", fence(CLOSE)) + sent("r", fence(CREATE)) + replied("r", ok), "届いていない"),
        ("前の依頼への応答か次の依頼への応答かが定まらない",
         asked + sent("r", fence(CLOSE)) + replied("r", ok), "届いていない"),
        ("どの依頼へのものかが定まらない指摘の後に、終了通知で届いた指摘を、別の審査役の0件が消さない",
         asked + sent("r", fence(CLOSE)) + replied("r", bad) + notified("r", bad, "r") + started("s", fence(CREATE))
         + replied("s", ok), "未解決 2件"),
        ("どの依頼へのものかが定まらない指摘の後に、0件の申告が終了通知で届いた",
         asked + sent("r", fence(CLOSE)) + replied("r", bad) + notified("r", ok, "r"), "未解決 2件"),
        ("どの依頼へのものかが定まらない申告の後に、0件の申告が終了通知で届いた",
         asked + sent("r", fence(CLOSE)) + replied("r", ok) + notified("r", ok, "r"), None),
        ("まだ応答していないことを告げる終了通知の後に、次の依頼をした",
         started("r", fence(CLOSE)) + notified("r", "背景の処理を待っている。", "r") + sent("r", fence(CREATE))
         + replied("r", ok), "届いていない"),
        ("前の依頼への応答に続けて、次の依頼への応答も届いた",
         started("r", fence(CLOSE)) + sent("r", fence(CREATE)) + replied("r", ok) + replied("r", ok), None),
        ("同じ名前で後から起動した審査役へ継続した",
         started("r", fence(CLOSE), agent_id="id-old") + started("r", "待て") + replied("r", ok)
         + sent("r", fence(CREATE)) + replied("r", ok), None),
    ):
        path = tmp / "transcript.jsonl"
        path.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows), encoding="utf-8")
        reason = approval_problem(CREATE, str(path))
        check(label, reason if needle is None else needle in (reason or ""), None if needle is None else True)

    path.write_text("\n".join(json.dumps(row) for row in asked + replied("r", ok)), encoding="utf-8")
    for label, data, needle in (
        ("審査した投稿を通す", shell(CREATE, adopter, transcript_path=str(path)), None),
        ("転写を読めない", shell(CREATE, adopter), "転写を読めず"),
        ("PowerShell からの投稿", shell(CREATE, adopter, "PowerShell", str(path)), "Bash ツール"),
        ("Status を変える", shell(MARK, adopter), None),
        ("Status の変更に別の投稿を続ける", shell(MARK + " && " + CLOSE, adopter), "単独"),
        ("別のツール", shell(CREATE, adopter, "Write"), None),
        ("辞書でない入力", [], None),
        ("command が文字列でない", {"tool_name": "Bash", "tool_input": {"command": 1}}, None),
    ):
        reason = decide(data)
        check(label, reason if needle is None else needle in (reason or ""), None if needle is None else True)

    def launched(data, *options):
        return subprocess.run([sys.executable, __file__, *options], capture_output=True, check=False,
                              input=json.dumps(data, ensure_ascii=False).encode("utf-8")).stdout.decode("utf-8")

    output = json.loads(launched(shell(CREATE, adopter)) or "{}").get("hookSpecificOutput", {})
    check("ハーネスと同じ形の入力", output.get("permissionDecision"), "deny")
    for label, data, expected in (
        ("審査した投稿かへの答え", shell(CREATE, adopter, transcript_path=str(path)), "reviewed"),
        ("審査していない投稿かへの答え", shell(CREATE, adopter), ""),
        ("Status の変更かへの答え", shell(MARK, adopter), "reviewed"),
        ("ボードへの追加かへの答え", shell(ON_BOARD, adopter), "reviewed"),
        ("別のボードの Status の変更かへの答え", shell(MARK.replace(BOARD_ID, "PVT_other"), adopter), ""),
        ("Status の変更に別の書き込みを続けた形かへの答え", shell(MARK + " && gh project delete 1", adopter), ""),
        ("投稿でないコマンドかへの答え", shell("gh issue list", adopter, transcript_path=str(path)), ""),
    ):
        check(label, launched(data, "--reviewed").strip(), expected)

    for failure in failures:
        print("FAIL " + failure)
    print("ALL PASS" if not failures else "SOME FAILED", f"({cases} cases)")
    return 1 if failures else 0


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.exit(selftest())
    main()
