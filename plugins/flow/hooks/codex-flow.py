#!/usr/bin/env python3
"""Codex の SessionStart・PreToolUse・Stop フック。

呼び出し形: python3 codex-flow.py
標準入力: Codex のフック JSON。標準出力: 同じイベントのフック応答 JSON または空。
--selftest で CLI 起動とフックイベントの判定を検査する。
"""

import importlib.util
import json
import math
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def hook(name):
    return load(name.replace("-", "_"), ROOT / "hooks" / (name + ".py"))


def session_context():
    stop = hook("announce-stop-protocol")
    usage = hook("announce-usage-limit-response")
    execution = ROOT / "docs" / "guidance" / "execution.md"
    adoption = ROOT / "docs" / "criteria" / "adoption.md"
    return (stop.build_context(codex=True) + "\n" + usage.build_context() + "\n"
            f"Codex の起動・監視・停止は {execution} に従う。"
            "待機中は実行ツールのセッションを監視し、手番を終了しない。"
            "自律進行の着手範囲は終端番号を含む n-m の形で申告する。"
            f"flow スキルに着手する前に {adoption} の Codex 用導入検査を確認する。")


def flow_entrypoint(command):
    """起動する同梱エントリポイントに要る導入契約の区分。コミットの入口があれば "dev"、レビュー・相談の CLI かイシューの投稿の入口だけなら "base"、どれも無ければ None。"""
    parser = hook("codex-guard-git-write")
    try:
        words = parser.words(command_text(command, parser))
    except ValueError:
        return None
    tiers = set()
    segment = []
    for token, quoted in words + [("\n", False)]:
        if quoted or token not in parser.OPERATORS:
            segment.append(token)
            continue
        for position in parser.command_positions(segment):
            args = segment[position:]
            name = parser.program(args[0]).removesuffix(".cmd").removesuffix(".ps1")
            if name in parser.SHELLS:
                tiers.update(flow_entrypoint(text) for text in parser.shell_commands(args))
            if name in ("python", "python3", "py"):
                if any(Path(value).name == "codex_commit.py" for value in args[1:]):
                    tiers.add("dev")
                if any(Path(value).name == "codex_issue.py" for value in args[1:]):
                    tiers.add("base")
                if len(args) > 4 and Path(args[1]).name == "run_capped.py" and args[3] == "--":
                    args = args[4:]
                    name = parser.program(args[0]).removesuffix(".cmd").removesuffix(".ps1")
            if ((name == "claude" and any(value in ("-p", "--print") for value in args[1:]))
                    or (name == "codex" and "exec" in args[1:])):
                tiers.add("base")
        segment = []
    return "dev" if "dev" in tiers else "base" if "base" in tiers else None


def adoption_command(command, cwd):
    """単独で実行する同梱の Codex 用導入検査なら (対象ルート, 区分, 検査済みのルートを付けたコマンド)。ほかは None。"""
    word = r"""(?:"[^"$`%\r\n]+"|'[^"'$`%\r\n]+'|[\w./\\:-]+)"""
    if not re.fullmatch(rf"(?:python3?|py)(?:[ \t]+{word})+", command.strip()):
        return None
    words = re.findall(word, command)
    args = [value[1:-1] if value[0] in "\"'" else value for value in words]
    contract = load("check_adoption", ROOT / "contract" / "check_adoption.py")
    try:
        if (Path(cwd) / args[1]).resolve() != ROOT / "contract" / "check_adoption.py":
            return None
        host, tier, _, roots = contract.arguments(args[2:])
    except (ValueError, OSError):
        return None
    root = (Path(cwd) / (roots[0] if roots else ".")).resolve()
    if host != "codex" or re.search(r'["$`%]', str(root)):
        return None
    target = words[-len(roots):] if roots else []
    return root, tier, " ".join([*words[:2], f'--host codex --tier {tier} --codex-verified "{root}"', *target])


def command_text(command, parser):
    output = []
    documents = []
    string_quote = None
    document = re.compile(r"(?<!<)<<(-?)\s*(['\"]?)([A-Za-z_]\w*)\2")
    substitution = re.compile(r"(?<!\\)(?:\$\((?:[^()]|\([^()]*\))*\)|`[^`]*`)")
    for line in command.splitlines(keepends=True):
        if string_quote:
            if line.startswith(string_quote + "@"):
                string_quote = None
                output.append(line[2:])
            continue
        if documents:
            delimiter, tabs, expanded, body = documents[0]
            if (line.lstrip("\t") if tabs else line).rstrip("\r\n") == delimiter:
                documents.pop(0)
                output.extend(found + "\n" for found in substitution.findall("".join(body)) if expanded)
            body.append(line)
            continue
        string = re.search(r"@(['\"])\s*$", line)
        if string:
            string_quote = string.group(1)
            output.append(line[:string.start()] + '""\n')
            continue
        matches = []
        for match in document.finditer(line):
            try:
                parser.words(line[:match.start()])
            except ValueError:
                if re.search(r"\$\([^()]*$", line[:match.start()]) is None:
                    continue
            matches.append(match)
        documents.extend((match.group(3), bool(match.group(1)), not match.group(2), []) for match in matches)
        for match in reversed(matches):
            line = line[:match.start()] + line[match.end():]
        output.append(line)
    return "".join(output)


def cli_reason(command):
    parser = hook("codex-guard-git-write")
    command = command_text(command, parser)
    try:
        tokens = parser.words(command)
    except ValueError:
        if re.search(r"\bclaude(?:\.exe|\.cmd)?\s+.*(?:-p|--print)|\bcodex(?:\.exe|\.cmd)?\s+exec\b", command):
            return "CLI の起動引数を確認できない。引用符を閉じて起動する。"
        return None
    segment = []
    for word, quoted in tokens + [("\n", False)]:
        if quoted or word not in parser.OPERATORS:
            segment.append(word)
            continue
        for position in parser.command_positions(segment):
            args = segment[position:]
            name = parser.program(args[0]).removesuffix(".cmd").removesuffix(".ps1")
            if name in parser.SHELLS:
                for nested in parser.shell_commands(args):
                    if reason := cli_reason(nested):
                        return reason
            capped = False
            if name in ("python", "python3", "py") and len(args) > 4:
                runner = Path(args[1]).resolve()
                if runner == ROOT / "skills" / "run-and-bench" / "run_capped.py" and args[3] == "--":
                    try:
                        cap = float(args[2])
                        capped = math.isfinite(cap) and 0 < cap <= hook("guard-idle-stop").WAIT_CAP_SECS
                    except ValueError:
                        pass
                    args = args[4:]
                    name = parser.program(args[0]).removesuffix(".cmd").removesuffix(".ps1")
            if name in ("python", "python3", "py"):
                for index in range(1, len(args)):
                    inner = parser.program(args[index]).removesuffix(".cmd").removesuffix(".ps1")
                    if ((inner == "claude" and any(value in ("-p", "--print") for value in args[index + 1:]))
                            or (inner == "codex" and "exec" in args[index + 1:])):
                        args, name = args[index:], inner
                        break
            claude = name == "claude" and any(value in ("-p", "--print") for value in args[1:])
            codex = name == "codex" and "exec" in args[1:]
            if not (claude or codex):
                continue
            if not capped:
                return "レビュー・相談の CLI は同梱 run_capped.py の配下で、スキルの時間上限以内に起動する。"
            if claude:
                values = {}
                key = None
                for value in args[1:]:
                    if value.startswith("--"):
                        key, _, inline = value.partition("=")
                        values[key] = [inline] if inline else []
                    elif key:
                        values[key].append(value)
                tools = {item for value in values.get("--tools", []) for item in value.split(",")}
                allowed = {item for value in values.get("--allowedTools", []) for item in value.split(",")}
                denied = {item for value in values.get("--disallowedTools", []) for item in value.split(",")}
                if (values.get("--model") not in (["opus"], ["fable"])
                        or tools != {"Read", "Grep", "Glob"}
                        or allowed != {"Read", "Grep", "Glob"}
                        or not {"Edit", "Write", "NotebookEdit", "Bash"} <= denied
                        or values.get("--permission-mode") != ["dontAsk"]):
                    return "Claude レビューは opus または fable を指定し、Read・Grep・Glob のみを許可し、書き込みツールを拒否する。"
            else:
                modes = [value.split("=", 1)[1].strip('"\'') for value in args if value.startswith("sandbox_mode=")]
                modes.extend(args[i + 1] for i, value in enumerate(args[:-1]) if value in ("-s", "--sandbox"))
                modes.extend(value.split("=", 1)[1] for value in args if value.startswith("--sandbox="))
                if any(value in args for value in ("--dangerously-bypass-approvals-and-sandbox", "--approve-for-me")):
                    return "レビュー・相談の sandbox_mode を迂回するオプションは使えない。"
                if ("review" in args or "resume" in args) and (not modes or set(modes) != {"read-only"}):
                    return "Codex レビューは sandbox_mode=read-only で起動する。"
                if not modes or not set(modes) <= {"read-only", "workspace-write"}:
                    return "Codex 相談は sandbox_mode を明示して起動する。"
        segment = []
    return None


def issue_reason(command, cwd):
    gate = hook("guard-harness-issue")
    if gate.WORKING_MARK.fullmatch(command.strip()) or not gate.posts_to_harness(command, cwd):
        return None
    return (f"harness リポジトリのイシューへ投稿できるのは {(ROOT / 'scripts' / 'codex_issue.py').as_posix()} だけである。"
            "flow:harness-issue スキルの手順に従い、同スクリプトで審査と投稿を行う。")


def patch_documents(command, cwd):
    lines = command.splitlines()
    changes = []
    index = 0
    while index < len(lines):
        header = lines[index]
        kind = next((name for name in ("Add", "Update", "Delete") if header.startswith(f"*** {name} File: ")), None)
        if kind is None:
            index += 1
            continue
        path = Path(cwd) / header.split(": ", 1)[1]
        index += 1
        body = []
        while index < len(lines) and not lines[index].startswith(("*** Add File:", "*** Update File:",
                                                                  "*** Delete File:", "*** End Patch")):
            body.append(lines[index])
            index += 1
        if kind == "Delete":
            continue
        try:
            before = path.read_text(encoding="utf-8") if kind == "Update" else ""
        except OSError:
            continue
        destination = path
        if body[:1] and body[0].startswith("*** Move to: "):
            destination = Path(cwd) / body.pop(0).split(": ", 1)[1]
        if kind == "Add":
            after = "\n".join(line[1:] for line in body if line.startswith("+")) + "\n"
        else:
            after_lines = before.splitlines()
            old, new = [], []
            position = 0

            def apply_chunk(start, end=False):
                if not old:
                    after_lines.extend(new)
                    return len(after_lines)
                offsets = list(range(start, len(after_lines) - len(old) + 1))
                if end:
                    offsets.reverse()
                for normalize in (lambda value: value, str.rstrip, str.strip):
                    expected = [normalize(line) for line in old]
                    for offset in offsets:
                        if [normalize(line) for line in after_lines[offset:offset + len(old)]] == expected:
                            after_lines[offset:offset + len(old)] = new
                            return offset + len(new)
                raise ValueError("パッチの文脈が一致しない")

            try:
                for line in body + ["@@"]:
                    if line.startswith("@@") or line == "*** End of File":
                        if old or new:
                            position = apply_chunk(position, line == "*** End of File")
                            old, new = [], []
                        if line.startswith("@@ "):
                            target = line[3:]
                            for normalize in (lambda value: value, str.rstrip, str.strip):
                                offset = next((i for i in range(position, len(after_lines))
                                               if normalize(after_lines[i]) == normalize(target)), None)
                                if offset is not None:
                                    position = offset + 1
                                    break
                    elif line.startswith(" "):
                        old.append(line[1:])
                        new.append(line[1:])
                    elif line.startswith("-"):
                        old.append(line[1:])
                    elif line.startswith("+"):
                        new.append(line[1:])
            except ValueError:
                continue
            after = "\n".join(after_lines) + "\n"
        changes.append((destination, before if destination == path else "", after))
    return changes


def patch_reason(command, cwd):
    hygiene = hook("guard-artifact-hygiene")
    contract = load("check_adoption", ROOT / "contract" / "check_adoption.py")
    for path, before, after in patch_documents(command, cwd):
        if hygiene.applicable_atoms(str(path)) and not contract.hygiene_exempt(path, cwd):
            reason = hygiene.evaluate("Write", {"file_path": str(path), "content": after}, before)
            if reason:
                return reason
    return None


def decide(data):
    event = data.get("hook_event_name")
    if event == "SessionStart":
        context = session_context()
        contract = load("check_adoption", ROOT / "contract" / "check_adoption.py")
        root = data.get("cwd") or Path.cwd()
        dev_lacking = contract.dev_only_problems(root)
        problems = contract.check(root, host="codex", tier="base")
        if problems:
            context = ("導入契約に不足がある。最初の応答でユーザーへ伝える:\n" + "\n".join(problems)
                       + f"\n{contract.ADOPTION_DOC} を確認する。\n\n" + context)
        else:
            tiers = "基本条項" if dev_lacking else "基本条項・開発条項"
            context = f"Codex 用導入検査: {tiers} 合格(対象ルート: {Path(root).resolve()})\n\n" + context
        return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": context}}
    if event == "Stop":
        language = hook("guard-reply-language")
        reason = language.decide(data)
        if reason:
            reason = language.TAG + " " + reason
        idle = hook("guard-idle-stop")
        if reason is None:
            if isinstance(data.get("last_assistant_message"), str) and idle.last_line(data["last_assistant_message"]) == idle.WAIT:
                reason = f"待機は {ROOT / 'docs' / 'guidance' / 'execution.md'} に従い、同じ実行セッションで続ける。"
            else:
                _, reason = idle.decide(data)
                if reason == idle.REASON_NO_MARKER:
                    reason = "末尾行を停止宣言だけにして報告する。\n" + session_context()
        if reason is None:
            reason = hook("guard-goal-completion").decide(data)
        return {"decision": "block", "reason": "[codex-flow] " + reason} if reason else None
    if event == "PreToolUse":
        language = hook("guard-reply-language")
        reason = language.decide(data)
        if reason:
            reason = language.TAG + " " + reason
        tool_input = data.get("tool_input")
        if reason is None and data.get("tool_name") == "Bash" and isinstance(tool_input, dict):
            command = tool_input.get("command")
            if isinstance(command, str):
                reason = cli_reason(command) or issue_reason(command, data.get("cwd") or Path.cwd())
            tier = flow_entrypoint(command) if isinstance(command, str) and reason is None else None
            if tier:
                contract = load("check_adoption", ROOT / "contract" / "check_adoption.py")
                problems = contract.check(data.get("cwd") or Path.cwd(), host="codex", tier=tier)
                if problems:
                    reason = "導入契約に不足がある:\n" + "\n".join(problems) + f"\n{contract.ADOPTION_DOC} を確認する。"
            adoption = adoption_command(command, data.get("cwd") or Path.cwd()) if (
                isinstance(command, str) and reason is None and not tier) else None
            if adoption:
                root, tier, updated = adoption
                contract = load("check_adoption", ROOT / "contract" / "check_adoption.py")
                problems = contract.check(root, host="codex", tier=tier)
                if not problems:
                    return {"hookSpecificOutput": {"hookEventName": event, "permissionDecision": "allow",
                                                   "updatedInput": {**tool_input, "command": updated}}}
                reason = "導入契約に不足がある:\n" + "\n".join(problems) + f"\n{contract.ADOPTION_DOC} を確認する。"
        if reason is None and data.get("tool_name") == "apply_patch" and isinstance(tool_input, dict):
            command = tool_input.get("command")
            if isinstance(command, str):
                reason = patch_reason(command, data.get("cwd") or Path.cwd())
        tool_name = data.get("tool_name")
        if reason is None and isinstance(tool_name, str) and tool_name.rsplit(".", 1)[-1] in (
            "request_user_input", "request_user_input_async", "AskUserQuestion",
        ):
            reason = hook("guard-autonomous-question").decide({**data, "tool_name": "AskUserQuestion"})
        if reason:
            return {"hookSpecificOutput": {"hookEventName": event, "permissionDecision": "deny",
                                           "permissionDecisionReason": "[codex-flow] " + reason}}
    return None


def main():
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    try:
        data = json.load(sys.stdin)
    except (json.JSONDecodeError, UnicodeDecodeError, EOFError):
        return
    if not isinstance(data, dict):
        return
    sys.argv = [sys.argv[0], str(ROOT)]
    output = decide(data)
    if output:
        print(json.dumps(output, ensure_ascii=False))


def selftest():
    import os
    import subprocess
    from types import SimpleNamespace
    from unittest.mock import patch

    runner = ROOT / "skills" / "run-and-bench" / "run_capped.py"
    prefix = f'python3 "{runner}" 900 -- '
    valid = ('claude -p --model opus --permission-mode dontAsk --tools Read,Grep,Glob '
             '--allowedTools Read Grep Glob --disallowedTools Edit Write NotebookEdit Bash')
    cases = [(prefix + valid, False), (valid, True), (prefix + valid.replace("opus", "fable"), False),
             (prefix + valid.replace("opus", "sonnet"), True),
             (prefix + valid.replace("Read,Grep,Glob", "Read,Grep,Glob,Bash"), True),
             (prefix + valid.replace("NotebookEdit Bash", "NotebookEdit"), True),
             (prefix.replace("900", "nan") + valid, True),
             (prefix.replace("900", "901") + valid, True),
             ('python3 other.py 900 -- claude -p --model sonnet', True),
             ('python3 other.py 900 -- codex exec --json -c sandbox_mode=read-only -', True),
             ('python3 scripts/run_selftests.py -p exec', False),
             (prefix + 'codex exec review --json -c sandbox_mode=read-only -', False),
             (prefix + 'codex exec review --json -', True),
             (prefix + 'codex exec --skip-git-repo-check --json -c sandbox_mode=read-only -', False),
             (prefix + 'codex exec review -c sandbox_mode=read-only -s workspace-write -', True),
             (prefix + 'codex exec --json -', True),
             (prefix + 'codex exec --json -c sandbox_mode=danger-full-access -', True),
             (prefix + 'codex exec --json -c sandbox_mode=read-only --dangerously-bypass-approvals-and-sandbox -', True),
             (prefix + 'codex exec --json -c sandbox_mode=read-only --approve-for-me -', True),
             ('codex exec --json -c sandbox_mode=read-only -', True),
             ('echo "claude -p"', False),
             ("printf '%s' \"Claude's", False),
             ('claude -p "Claude', True),
             ('codex exec "Claude', True),
             (prefix + valid + " <<'EOF'\nClaude's\ncodex exec を調べる\nEOF\n", False),
             ("$prompt=@'\nClaude's\ncodex exec を調べる\n'@\n" + prefix + valid, False),
             ("cat <<EOF\ncodex exec を調べる\nEOF\ncodex exec -\n", True)]
    failures = [command for command, denied in cases if bool(cli_reason(command)) != denied]
    for shell in ("bash -lc", "eval", "powershell"):
        if cli_reason(shell + " 'claude -p --model sonnet --tools Bash'") is None:
            failures.append(f"入れ子の無保護 CLI を通す: {shell}")
    for shell in ("powershell -ExecutionPolicy Bypass -Command ", "powershell -exec bypass "):
        if cli_reason(shell + "claude -p --model sonnet --tools Bash") is None:
            failures.append("オプション値の後の無保護 CLI を通す")
    if cli_reason("powershell -exec bypass " + prefix + valid) is not None:
        failures.append("オプション値の後の正規 CLI を拒否する")
    if flow_entrypoint("echo pwsh -Command 'python3 scripts/codex_commit.py --help'"):
        failures.append("シェル名を出力するだけの命令を起動と誤認する")
    if flow_entrypoint("python3 scripts/codex_issue.py < request.json") != "base":
        failures.append("イシューの投稿の入口に基本条項を求めない")
    for command, denied in (("gh issue create --repo skyflash521/harness --title a --body b", True),
                            ("gh issue edit 3 --repo skyflash521/harness --add-assignee '@me'", False),
                            ("gh issue list --repo skyflash521/harness", False)):
        answer = decide({"hook_event_name": "PreToolUse", "tool_name": "Bash", "cwd": str(ROOT),
                         "tool_input": {"command": command}})
        if ("codex_issue.py" in json.dumps(answer)) != denied:
            failures.append(f"harness のイシューへの直接の投稿の判定が逆: {command}")
    def entry(script, matcher=None):
        group = {"hooks": [{"type": "command", "command": f'python3 "${{PLUGIN_ROOT}}/hooks/{script}"'}]}
        return {"matcher": matcher, **group} if matcher else group

    registered = json.loads((ROOT / "hooks" / "codex-hooks.json").read_text(encoding="utf-8"))
    if registered != {"hooks": {
        "SessionStart": [entry("codex-flow.py", "startup|resume|clear|compact")],
        "PreToolUse": [entry("codex-guard-git-write.py", "^Bash$"), entry("codex-flow.py", ".*")],
        "Stop": [entry("codex-flow.py")],
    }}:
        failures.append("Codex は信頼を登録の位置と定義に結び付けるので、登録を変えない。"
                        "フックの増減は codex-flow.py で行う")

    actual_load = load
    for problems, dev_lacking in (([], []), ([], ["条項1: 検証手順書が無い"]),
                                  (["条項3(Codex): 必須フックが無効または未信頼"], [])):
        received = []

        def check(root, host, tier):
            received.append((root, host, tier))
            return problems

        contract = SimpleNamespace(check=check, dev_only_problems=lambda root: dev_lacking,
                                   ADOPTION_DOC=ROOT / "docs" / "criteria" / "adoption.md")
        with patch(__name__ + ".load", side_effect=lambda name, path:
                   contract if name == "check_adoption" else actual_load(name, path)):
            context = decide({"hook_event_name": "SessionStart", "cwd": str(ROOT)})["hookSpecificOutput"]
        if context["hookEventName"] != "SessionStart" or any(
                clause not in context["additionalContext"] for clause in (
                    "[停止: 完了]", "着手範囲", "execution.md", "adoption.md", "手番を終了しない")):
            failures.append("SessionStart: Codex の実行・停止・導入の文脈が不足する")
        if set(received) != {(str(ROOT), "codex", "base")}:
            failures.append(f"SessionStart: Codex の導入検査に cwd・host・区分を渡していない: {received}")
        if ("最初の応答でユーザーへ伝える" in context["additionalContext"]) != bool(problems) or any(
                problem not in context["additionalContext"] for problem in problems):
            failures.append("SessionStart: 導入契約の不足を文脈へ示さない、または不足が無いのに示す")
        tiers = "基本条項" if dev_lacking else "基本条項・開発条項"
        passed = f"Codex 用導入検査: {tiers} 合格(対象ルート: {ROOT})"
        if (problems and "合格(" in context["additionalContext"]) or (
                not problems and not context["additionalContext"].startswith(passed)):
            failures.append("SessionStart: 満たした区分の合格を対象ルート付きで示さない、または不足があるのに示す")

    for message, expected in (
        ("確認しました。\n[停止: 完了]", None),
        ("確認しました。", "adoption.md"),
        ("結果を待ちます。\n[停止: 待機]", "同じ実行セッション"),
        ("I have completed the task.\n[停止: 完了]", "guard-reply-language"),
    ):
        result = decide({"hook_event_name": "Stop", "last_assistant_message": message})
        if (expected is None and result is not None) or (expected is not None and (
                not result or result.get("decision") != "block" or expected not in result.get("reason", ""))):
            failures.append(f"Stop: {message}")

    for problems in ([], ["条項1: 検証手順書が無い"]):
        received = []

        def check(root, host, tier):
            received.append((root, host, tier))
            return problems

        contract = SimpleNamespace(check=check, ADOPTION_DOC=ROOT / "docs" / "criteria" / "adoption.md")
        for command in (prefix + valid, 'pwsh -Command "python3 scripts/codex_commit.py --help"',
                        'bash -c "python3 scripts/codex_commit.py --help"',
                        'cmd /c "python3 scripts/codex_commit.py --help"',
                        'eval "python3 scripts/codex_commit.py --help"',
                        'powershell "python3 scripts/codex_commit.py --help"',
                        'powershell -ExecutionPolicy Bypass -Command python3 scripts/codex_commit.py --help',
                        'powershell -exec bypass python3 scripts/codex_commit.py --help'):
            received.clear()
            with patch(__name__ + ".load", side_effect=lambda name, path:
                       contract if name == "check_adoption" else actual_load(name, path)):
                result = decide({"hook_event_name": "PreToolUse", "tool_name": "Bash", "cwd": str(ROOT),
                                 "tool_input": {"command": command}})
            if set(received) != {(str(ROOT), "codex", "base" if command == prefix + valid else "dev")}:
                failures.append(f"PreToolUse: Codex の導入検査に cwd・host・区分を渡していない: {received}")
            if (not problems and result is not None) or (problems and (
                    not result or result["hookSpecificOutput"].get("permissionDecision") != "deny"
                    or problems[0] not in result["hookSpecificOutput"].get("permissionDecisionReason", ""))):
                failures.append("PreToolUse: 導入検査の結果を許可・拒否へ接続していない")

    script = ROOT / "contract" / "check_adoption.py"
    contract = actual_load("check_adoption", script)
    repository = ROOT.parents[1]
    for problems, command, expected, checked in (
            ([], f'python3 "{script}" --host codex plugins', "allow", (repository / "plugins", "dev")),
            ([], f"python3 '{script}' --host codex --tier base", "allow", (repository, "base")),
            ([], f"python3 '{script}' --host codex \"o'brien (archive)\"", "allow", (repository / "o'brien (archive)", "dev")),
            (["不足"], f'python3 "{script}" --host codex .', "deny", (repository, "dev")),
            ([], f'python3 "{script}" --host claude .', None, None),
            ([], f'python3 "{script}" --host codex . ; echo done', None, None),
            ([], f'python3 "{script}" --host codex #note', None, None),
            ([], f"python3 '{script}' --host codex 'o''brien'", None, None),
            ([], 'python3 other/check_adoption.py --host codex .', None, None)):
        received = []

        def check(root, host, tier):
            received.append((root, tier))
            return problems

        with patch.object(contract, "check", check), patch(
                __name__ + ".load", side_effect=lambda name, path:
                contract if name == "check_adoption" else actual_load(name, path)):
            result = decide({"hook_event_name": "PreToolUse", "tool_name": "Bash", "cwd": str(repository),
                             "tool_input": {"command": command}})
        output = result["hookSpecificOutput"] if result else {}
        updated = (output.get("updatedInput") or {}).get("command", "")
        want = f'--tier {checked[1]} --codex-verified "{checked[0]}"' if expected == "allow" else ""
        if output.get("permissionDecision") != expected or set(received) != ({checked} if checked else set()) or (
                want not in updated or bool(want) != bool(updated)) or (
                expected == "deny" and "不足" not in output.get("permissionDecisionReason", "")):
            failures.append(f"PreToolUse: 導入検査のコマンドへの検査結果の反映: {command} {result}")

    for content, denied in (("確認できます。", False), ("今回の変更です。", True)):
        command = f"*** Begin Patch\n*** Add File: docs/sample.md\n+{content}\n*** End Patch"
        result = decide({"hook_event_name": "PreToolUse", "tool_name": "apply_patch", "cwd": str(ROOT.parents[1]),
                         "tool_input": {"command": command}})
        if bool(result) != denied:
            failures.append("PreToolUse: apply_patch の成果物衛生")

    outside = Path(Path.cwd().anchor) / "flow-codex-probe-absent"
    contract = actual_load("check_adoption", ROOT / "contract" / "check_adoption.py")
    for command, needle in ((prefix + 'codex exec --json -c sandbox_mode=read-only -', None),
                            ("python3 scripts/codex_commit.py --help", "git 管理外"),
                            ("bash -c \"python3 scripts/codex_commit.py --help\"; " + prefix + "codex exec -s read-only -",
                             "git 管理外")):
        with patch.object(contract, "codex_settings", return_value=[]), patch(
                __name__ + ".load", side_effect=lambda name, path:
                contract if name == "check_adoption" else actual_load(name, path)):
            result = decide({"hook_event_name": "PreToolUse", "tool_name": "Bash", "cwd": str(outside),
                             "tool_input": {"command": command}})
        reason = result["hookSpecificOutput"]["permissionDecisionReason"] if result else None
        if (needle is None and reason is not None) or (needle is not None and (not reason or needle not in reason)):
            failures.append(f"PreToolUse: git 管理外の cwd での区分別の導入検査: {command} {reason!r}")

    content = "今回の変更です。"
    for cwd, path, denied in ((outside, "docs/sample.md", False),
                              (outside, ROOT.parents[1] / "docs" / "sample.md", True)):
        command = f"*** Begin Patch\n*** Add File: {path}\n+{content}\n*** End Patch"
        result = decide({"hook_event_name": "PreToolUse", "tool_name": "apply_patch", "cwd": str(cwd),
                         "tool_input": {"command": command}})
        if bool(result) != denied:
            failures.append(f"PreToolUse: git 管理外の cwd での apply_patch の成果物衛生: {path}")

    for payload, expected in (("{", None), ("[]", None), ("{}", None),
                              (json.dumps({"hook_event_name": "PreToolUse", "tool_name": None}), None),
                              (json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash",
                                           "tool_input": [1]}), None),
                              (json.dumps({"hook_event_name": "SessionStart"}), "additionalContext")):
        result = subprocess.run([sys.executable, __file__], input=payload.encode("utf-8"),
                                capture_output=True, env={**os.environ, "FLOW_UNATTENDED": "1"})
        if result.returncode or (expected is None and result.stdout.strip()) or (
                expected is not None and expected not in result.stdout.decode("utf-8")):
            failures.append("フック JSON 入出力の往復")
    for command in failures:
        print("FAIL " + command)
    print("SOME FAILED" if failures else "ALL PASS")
    return bool(failures)


if __name__ == "__main__":
    sys.exit(selftest()) if sys.argv[1:] == ["--selftest"] else main()
