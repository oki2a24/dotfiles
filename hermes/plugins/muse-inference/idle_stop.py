#!/usr/bin/env python3
"""muse-inference サーバーを一定時間の無活動後に停止する切り離しプロセス。

Hermes プラグイン (``~/.hermes/plugins/muse-inference/__init__.py``) から起動され、
``~/.cache/muse-inference/hermes-state.json`` を読んで次をすべて満たすときに停止する:

- 実行中リクエストがない
- 最終活動から一定時間 (``MUSE_INFERENCE_IDLE_TIMEOUT_MS``、既定5分) 経過した
- プラグインが起動したサーバー (``owner_pid``) で、いまもポート 8000 で待ち受けている
"""

from __future__ import annotations

import fcntl
import json
import os
import signal
import subprocess
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, Optional

CACHE_DIR = Path.home() / ".cache" / "muse-inference"
STATE_FILE = CACHE_DIR / "hermes-state.json"
STATE_LOCK_FILE = CACHE_DIR / "hermes-state.lock"
ORIGIN = "http://127.0.0.1:8000"
HEALTH_URL = f"{ORIGIN}/health"
MODELS_URL = f"{ORIGIN}/v1/models"
LSOF = "/usr/sbin/lsof"
DEFAULT_IDLE_TIMEOUT_MS = 5 * 60 * 1000
STOP_TIMEOUT_S = 15.0
CHECK_INTERVAL_S = 5.0


def idle_timeout_seconds() -> float:
    """環境変数からアイドル停止までの秒数を求める。

    Returns:
        アイドル停止までの秒数。0 なら無効。
    """
    raw = os.environ.get("MUSE_INFERENCE_IDLE_TIMEOUT_MS")
    try:
        value = float(raw) if raw is not None else float(DEFAULT_IDLE_TIMEOUT_MS)
    except ValueError:
        value = float(DEFAULT_IDLE_TIMEOUT_MS)
    return value / 1000.0 if value > 0 else 0.0


def pid_alive(pid: Any) -> bool:
    """プロセスが生存しているか確認する。

    Args:
        pid: 確認する PID。

    Returns:
        生存していれば True。
    """
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def read_state() -> Dict[str, Any]:
    """状態ファイルを排他ロックして読み、死んだプロセスの記録を取り除く。

    Returns:
        ``active`` / ``last_activity`` / ``owner_pid`` を持つ辞書。
    """
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    with open(STATE_LOCK_FILE, "a+", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            state: Dict[str, Any] = {"active": {}, "last_activity": 0.0, "owner_pid": None}
            try:
                loaded = json.loads(STATE_FILE.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    state.update(loaded)
            except (OSError, ValueError):
                pass
            active = state.get("active")
            if not isinstance(active, dict):
                active = {}
            for key, pid in list(active.items()):
                if not pid_alive(pid):
                    active.pop(key, None)
            state["active"] = active
            if state.get("owner_pid") is not None and not pid_alive(state["owner_pid"]):
                state["owner_pid"] = None
            return state
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def clear_owner(expected_pid: int) -> None:
    """停止したサーバーの ``owner_pid`` を状態ファイルから消す。

    Args:
        expected_pid: 消す対象の PID。別の起動に変わっていたら何もしない。
    """
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    with open(STATE_LOCK_FILE, "a+", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            state: Dict[str, Any] = {}
            try:
                loaded = json.loads(STATE_FILE.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    state = loaded
            except (OSError, ValueError):
                return
            if state.get("owner_pid") == expected_pid:
                state["owner_pid"] = None
                STATE_FILE.write_text(json.dumps(state), encoding="utf-8")
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def http_ok(url: str, timeout: float) -> Optional[Any]:
    """URL に GET して 200 なら JSON を返す。失敗時は None。

    Args:
        url: 取得先 URL。
        timeout: タイムアウト秒。

    Returns:
        200 応答の JSON デコード結果。失敗時は None。
    """
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            if response.status != 200:
                return None
            return json.loads(response.read().decode("utf-8"))
    except Exception:
        return None


def is_ready() -> bool:
    """muse-inference サーバーが応答可能か確認する。

    Returns:
        ``/health`` が 200 を返せば True。
    """
    return http_ok(HEALTH_URL, 1.5) is not None


def is_muse_server() -> bool:
    """ポート 8000 で待ち受けているのが Muse Glimmer 1.5 か確認する。

    Returns:
        ``/v1/models`` に ``glimmer_1_5`` (executorch) が含まれれば True。
    """
    payload = http_ok(MODELS_URL, 1.5)
    if not isinstance(payload, dict):
        return False
    data = payload.get("data")
    if not isinstance(data, list):
        return False
    return any(
        isinstance(entry, dict)
        and entry.get("id") == "glimmer_1_5"
        and entry.get("owned_by") == "executorch"
        for entry in data
    )


def find_listener_pids() -> list:
    """ポート 8000 を待ち受けているプロセスの PID を取得する。

    Returns:
        待ち受け中の PID 一覧。取得できなければ空リスト。
    """
    try:
        completed = subprocess.run(
            [LSOF, "-tiTCP:8000", "-sTCP:LISTEN"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except Exception:
        return []
    if completed.returncode != 0:
        return []
    pids = []
    for token in completed.stdout.split():
        try:
            pids.append(int(token))
        except ValueError:
            continue
    return pids


def stop_owned_server(owner_pid: int) -> bool:
    """このプラグインが起動したサーバーを停止する。

    Args:
        owner_pid: 起動時に記録したサーバーの PID。

    Returns:
        停止処理を行ったら True。
    """
    if not is_muse_server():
        return False
    if owner_pid not in find_listener_pids():
        return False
    try:
        os.kill(owner_pid, signal.SIGTERM)
    except ProcessLookupError:
        return False
    deadline = time.monotonic() + STOP_TIMEOUT_S
    while time.monotonic() < deadline:
        if not is_ready():
            return True
        time.sleep(0.3)
    try:
        os.kill(owner_pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    return True


def main() -> int:
    """アイドル時間に達するまで監視し、条件を満たせばサーバーを停止する。

    Returns:
        終了コード (常に 0)。
    """
    timeout = idle_timeout_seconds()
    if timeout <= 0:
        return 0
    while True:
        state = read_state()
        if state["active"]:
            return 0
        owner_pid = state.get("owner_pid")
        if not isinstance(owner_pid, int) or not pid_alive(owner_pid):
            return 0
        last_activity = state.get("last_activity")
        if not isinstance(last_activity, (int, float)):
            last_activity = 0.0
        remaining = timeout - (time.time() - last_activity)
        if remaining > 0:
            time.sleep(min(remaining, CHECK_INTERVAL_S))
            continue
        if stop_owned_server(owner_pid):
            clear_owner(owner_pid)
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
