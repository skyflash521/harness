#!/usr/bin/env python3
"""経過時間の上限を超えたら子プロセスを強制終了する実行ラッパー。

外側ランナー(呼び出し元シェルのtimeout機構)や自動背景化に頼ると、背景化した子プロセスが
オーファン化してkillされず上限を超えて走り続けることがある。このラッパーはコマンド自身の
中で上限を持ち、Windows ではプロセスツリー全体を、それ以外では開始したプロセスグループを止める
(子孫が独自のセッションやプロセスグループへ移った場合はその限りではない)。**キル操作自体が失敗
しても、このラッパーと呼び出し側は無期限には待たない**: キル後は短い上限で1回だけ追加で待ち、
それでも終了しなければ失敗として報告して復帰する。子の標準出力・標準エラーは中継するので、
キルに失敗して子が生き残っても呼び出し側は復帰できる。

使い方: python3 run_capped.py <cap_seconds> -- <command...>
       --selftest で自己テスト。
終了コード: 上限を超えたら 124(キル自体の成否によらない)、それ以外は子の終了コード。
"""
import math
import os
import shutil
import subprocess
import sys
import threading

_POST_KILL_WAIT_SEC = 10.0
_RELAY_JOIN_TIMEOUT_SEC = 5.0


def _resolve_executable(token):
    """パス区切りを含む相対パスは絶対パスへ解決して返す。Windowsのsubprocess.Popen
    (shell=False)は相対パス(特にスラッシュ区切り)の実行ファイルを見つけられないことが
    あるため。パス区切りを含まないbare名は、Windowsでは PATH と PATHEXT で解決して返す。
    Popen は拡張子を補わず、.cmd が実体のコマンドを見つけられないため。"""
    if ("/" in token or "\\" in token) and not os.path.isabs(token):
        return os.path.abspath(token)
    if sys.platform == "win32":
        return shutil.which(token) or token
    return token


def _parse_args(args):
    if len(args) < 2 or args[1] != "--":
        return None, None
    try:
        cap_seconds = float(args[0])
    except ValueError:
        return None, None
    if not math.isfinite(cap_seconds) or cap_seconds <= 0:
        return None, None
    command = args[2:]
    if not command:
        return None, None
    command = [_resolve_executable(command[0])] + command[1:]
    return cap_seconds, command


def _relay(src, dst):
    """子の出力を逐次中継する。"""
    try:
        # read(n) は n バイト溜まるか EOF まで戻らないが、read1(n) はその時点の分だけ返す。
        for chunk in iter(lambda: src.read1(4096), b""):
            dst.write(chunk)
            dst.flush()
    except (OSError, ValueError):
        pass
    finally:
        try:
            src.close()
        except OSError:
            pass


def _wait_after_kill(proc):
    try:
        proc.wait(timeout=_POST_KILL_WAIT_SEC)
    except subprocess.TimeoutExpired:
        print("[run_capped] process still alive after kill attempt; giving up without "
              "blocking indefinitely", file=sys.stderr)
    except OSError as exc:
        print(f"[run_capped] failed to wait for process: {exc}", file=sys.stderr)


def _kill_windows(proc):
    try:
        result = subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                                 capture_output=True, text=True, timeout=_POST_KILL_WAIT_SEC)
        if result.returncode != 0:
            print(f"[run_capped] taskkill failed (code {result.returncode}): "
                  f"{result.stderr.strip()}", file=sys.stderr)
    except subprocess.TimeoutExpired:
        print("[run_capped] taskkill itself timed out", file=sys.stderr)
    except OSError as exc:
        print(f"[run_capped] failed to invoke taskkill: {exc}", file=sys.stderr)
    _wait_after_kill(proc)


def _kill_posix(proc):
    import os
    import signal

    try:
        pgid = os.getpgid(proc.pid)
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        pass  # 既に終了している(TimeoutExpired直後の競合)
    except OSError as exc:
        print(f"[run_capped] failed to send SIGKILL: {exc}", file=sys.stderr)
    _wait_after_kill(proc)


def main():
    args = sys.argv[1:]
    cap_seconds, command = _parse_args(args)
    if cap_seconds is None:
        print("usage: run_capped.py <cap_seconds> -- <command...>", file=sys.stderr)
        return 2

    popen_kwargs = {}
    if sys.platform != "win32":
        popen_kwargs["start_new_session"] = True
    proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             **popen_kwargs)
    # 非デーモンスレッドが生きている間、Python プロセスは終了しない。
    stdout_thread = threading.Thread(target=_relay, args=(proc.stdout, sys.stdout.buffer),
                                      daemon=True)
    stderr_thread = threading.Thread(target=_relay, args=(proc.stderr, sys.stderr.buffer),
                                      daemon=True)
    stdout_thread.start()
    stderr_thread.start()
    try:
        returncode = proc.wait(timeout=cap_seconds)
        stdout_thread.join(timeout=_RELAY_JOIN_TIMEOUT_SEC)
        stderr_thread.join(timeout=_RELAY_JOIN_TIMEOUT_SEC)
        return returncode
    except subprocess.TimeoutExpired:
        print(f"[run_capped] exceeded cap ({cap_seconds:.0f}s); killing", file=sys.stderr)
        if sys.platform == "win32":
            _kill_windows(proc)
        else:
            _kill_posix(proc)
        return 124


def selftest():
    import contextlib
    import io
    import socket
    import tempfile
    import time
    from pathlib import Path

    failures = []

    def capped(cap, code, timeout=60):
        return subprocess.run([sys.executable, __file__, str(cap), "--", sys.executable, "-c", code],
                              capture_output=True, timeout=timeout, check=False)

    relayed = capped(20, "import sys; sys.stdout.buffer.write('日本語'.encode('utf-8')); "
                         "sys.stderr.buffer.write(b'to-stderr'); sys.exit(3)")
    if relayed.returncode != 3:
        failures.append(f"子の終了コードを返さない: {relayed.returncode}")
    if relayed.stdout != "日本語".encode("utf-8") or b"to-stderr" not in relayed.stderr:
        failures.append("子の標準出力・標準エラーを中継しない")
    with tempfile.TemporaryDirectory() as directory:
        name = "run-capped-probe"
        script = Path(directory, name + (".cmd" if sys.platform == "win32" else ""))
        script.write_text("@echo probe\n" if sys.platform == "win32" else "#!/bin/sh\necho probe\n",
                          encoding="utf-8")
        script.chmod(0o755)
        path = directory + os.pathsep + os.environ.get("PATH", "")
        found = subprocess.run([sys.executable, __file__, "20", "--", name], capture_output=True,
                               env={**os.environ, "PATH": path}, timeout=60, check=False)
        if found.returncode != 0 or b"probe" not in found.stdout:
            failures.append(f"PATH 上のコマンドを起動できない: {found.returncode} {found.stderr!r}")
    for args in (["0", "--", "x"], ["5", "x", sys.executable, "-c", ""], ["5", "--"]):
        result = subprocess.run([sys.executable, __file__, *args], capture_output=True, check=False)
        if result.returncode != 2:
            failures.append(f"使い方の誤りで 2 を返さない: {args}")
    with socket.create_server(("127.0.0.1", 0)) as server:
        return_limit = 30
        server.settimeout(return_limit)
        grandchild = (f"import socket; socket.create_connection({server.getsockname()!r}, "
                      f"timeout={2 * return_limit}).recv(1)")
        parent = ("import subprocess, sys, time; "
                  f"subprocess.Popen([sys.executable, '-c', {grandchild!r}], "
                  "stdout=sys.stdout, stderr=sys.stderr); time.sleep(30)")
        start = time.monotonic()
        result = capped(5, parent)
        if result.returncode != 124:
            failures.append(f"上限超過で 124 を返さない: {result.returncode}")
        if time.monotonic() - start > return_limit:
            failures.append("上限超過の後に復帰しない")
        problem = "孫プロセスが動き出す前に上限へ達した"
        try:
            with server.accept()[0] as connection:
                problem = "上限超過の後に孫プロセスが残る"
                connection.settimeout(return_limit)
                connection.recv(1)
        except socket.timeout:
            failures.append(problem)
        except ConnectionError:
            pass
    global _POST_KILL_WAIT_SEC
    saved = _POST_KILL_WAIT_SEC
    _POST_KILL_WAIT_SEC = 1.0
    survivor = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        start = time.monotonic()
        with contextlib.redirect_stderr(io.StringIO()):
            _wait_after_kill(survivor)
        if time.monotonic() - start > 5:
            failures.append("キルが効かない子を上限なしに待つ")
    finally:
        _POST_KILL_WAIT_SEC = saved
        survivor.kill()
        survivor.wait()
    for failure in failures:
        print("FAIL " + failure)
    print("ALL PASS" if not failures else "SOME FAILED")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(selftest() if sys.argv[1:] == ["--selftest"] else main())
