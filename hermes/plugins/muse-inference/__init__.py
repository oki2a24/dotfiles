"""Muse Glimmer 1.5 (muse-inference) をオンデマンド起動・アイドル停止する Hermes プラグイン。

opencode/plugins/muse-inference.js と同じ考え方で動く:

- ``127.0.0.1:8000`` へのリクエスト直前にサーバーが落ちていれば起動し、準備完了まで待つ
- レスポンス完了後に実行中リクエストを解除し、一定時間使われなければ停止する
- 停止するのはこのプラグインが起動したサーバー (PID を記録したもの) だけ
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import subprocess
import sys
import time
import urllib.request
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, Optional

logger = logging.getLogger(__name__)

BIN = Path.home() / ".local" / "bin" / "muse-inference"
ORIGIN = "http://127.0.0.1:8000"
HEALTH_URL = f"{ORIGIN}/health"
MODELS_URL = f"{ORIGIN}/v1/models"
CACHE_DIR = Path.home() / ".cache" / "muse-inference"
LOG_FILE = CACHE_DIR / "serve.log"
LOCK_FILE = CACHE_DIR / "autostart.lock"
STATE_FILE = CACHE_DIR / "hermes-state.json"
STATE_LOCK_FILE = CACHE_DIR / "hermes-state.lock"
START_TIMEOUT_S = 180.0
LOCK_STALE_S = 180.0


def _is_target(base_url: Any, provider: Any) -> bool:
    """リクエストの宛先が muse-inference サーバーか判定する。

    Args:
        base_url: Hermes が使う API のベース URL。
        provider: Hermes のプロバイダ名。

    Returns:
        宛先が muse-inference なら True。
    """
    url = str(base_url or "").strip().rstrip("/").lower()
    if url.startswith("http://127.0.0.1:8000") or url.startswith("http://localhost:8000"):
        return True
    return str(provider or "").strip().lower() == "muse-inference"


def _request_key(api_request_id: Any, session_id: Any) -> str:
    """実行中リクエストを識別するキーを作る。

    Args:
        api_request_id: Hermes が払い出すリクエスト ID。
        session_id: セッション ID。

    Returns:
        同一プロセス・同一リクエストで安定するキー。
    """
    ident = str(api_request_id or session_id or uuid.uuid4().hex)
    return f"{os.getpid()}:{ident}"


def _http_ok(url: str, timeout: float) -> Optional[Any]:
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


def _is_ready() -> bool:
    """muse-inference サーバーが応答可能か確認する。

    Returns:
        ``/health`` が 200 を返せば True。
    """
    return _http_ok(HEALTH_URL, 1.5) is not None


def _is_muse_server() -> bool:
    """ポート 8000 で待ち受けているのが Muse Glimmer 1.5 か確認する。

    Returns:
        ``/v1/models`` に ``glimmer_1_5`` (executorch) が含まれれば True。
    """
    payload = _http_ok(MODELS_URL, 1.5)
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


def _pid_alive(pid: Any) -> bool:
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


def _log_tail() -> str:
    """起動失敗時の調査用にサーバーログの末尾を返す。

    Returns:
        ログの末尾 (取得できなければ空文字)。
    """
    try:
        return LOG_FILE.read_text(encoding="utf-8", errors="replace")[-4000:]
    except OSError:
        return ""


def _empty_state() -> Dict[str, Any]:
    """状態ファイルの初期値を返す。

    Returns:
        ``active`` / ``last_activity`` / ``owner_pid`` を持つ辞書。
    """
    return {"active": {}, "last_activity": 0.0, "owner_pid": None}


def _prune_state(state: Dict[str, Any]) -> None:
    """状態から死んだプロセスの記録を取り除く。

    Args:
        state: 状態辞書 (その場で書き換える)。
    """
    active = state.get("active")
    if not isinstance(active, dict):
        active = {}
        state["active"] = active
    for key, pid in list(active.items()):
        if not _pid_alive(pid):
            active.pop(key, None)
    owner_pid = state.get("owner_pid")
    if owner_pid is not None and not _pid_alive(owner_pid):
        state["owner_pid"] = None
    if not isinstance(state.get("last_activity"), (int, float)):
        state["last_activity"] = 0.0


@contextmanager
def _state_guard() -> Iterator[Dict[str, Any]]:
    """状態ファイルを排他ロックして読み込み、変更を書き戻すコンテキスト。

    Yields:
        現在の状態辞書。ブロック終了時に ``hermes-state.json`` へ書き戻す。
    """
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    with open(STATE_LOCK_FILE, "a+", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            state = _empty_state()
            try:
                loaded = json.loads(STATE_FILE.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    state.update(loaded)
            except (OSError, ValueError):
                pass
            _prune_state(state)
            yield state
            STATE_FILE.write_text(json.dumps(state), encoding="utf-8")
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _mark_active(key: str) -> None:
    """実行中リクエストとして記録し、最終活動時刻を更新する。

    Args:
        key: リクエストを識別するキー。
    """

    with _state_guard() as state:
        state["active"][key] = os.getpid()
        state["last_activity"] = time.time()


def _release_active(key: str) -> None:
    """実行中リクエストの記録を解除し、必要ならアイドル停止ウォッチャーを起動する。

    Args:
        key: リクエストを識別するキー。
    """
    with _state_guard() as state:
        state["active"].pop(key, None)
        state["last_activity"] = time.time()
        idle_now = not state["active"]
    if idle_now and _is_ready():
        _spawn_watcher()


def _record_owner(pid: int) -> None:
    """このプラグインが起動したサーバーの PID を記録する。

    Args:
        pid: 起動したサーバーの PID。
    """
    with _state_guard() as state:
        state["owner_pid"] = pid
        state["last_activity"] = time.time()


def _spawn_watcher() -> None:
    """アイドル停止ウォッチャーを切り離して起動する。"""
    script = Path(__file__).with_name("idle_stop.py")
    try:
        subprocess.Popen(
            [sys.executable, str(script)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
    except Exception as exc:
        logger.warning("muse-inference アイドル停止ウォッチャーの起動に失敗しました: %s", exc)


def _acquire_lock() -> bool:
    """サーバー起動処理が多重化しないようロックを取得する。

    Returns:
        ロックを取得できれば True。
    """
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(LOCK_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        try:
            if time.time() - LOCK_FILE.stat().st_mtime > LOCK_STALE_S:
                LOCK_FILE.unlink()
        except FileNotFoundError:
            pass
        return False
    try:
        os.write(fd, json.dumps({"pid": os.getpid(), "startedAt": time.time()}).encode("utf-8"))
    finally:
        os.close(fd)
    return True


def _release_lock() -> None:
    """サーバー起動ロックを解放する。"""
    try:
        LOCK_FILE.unlink()
    except FileNotFoundError:
        pass


def _spawn_server() -> subprocess.Popen:
    """muse-inference serve をバックグラウンドで起動する。

    Returns:
        起動したサーバープロセス。
    """
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    log_fd = os.open(LOG_FILE, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    try:
        env = dict(os.environ)
        # Hermes は自身の venv を指す PYTHONPATH 等を子プロセスへ引き継ぐ。
        # muse-inference は別の Python (uv tool) で動くため、これらを外さないと
        # 互換性のない site-packages を読み込んで起動に失敗する。
        for name in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "PYTHONSTARTUP"):
            env.pop(name, None)
        env["PATH"] = f"{Path.home() / '.local' / 'bin'}:{env.get('PATH', '')}"
        return subprocess.Popen(
            [str(BIN), "serve", "--host", "127.0.0.1", "--port", "8000"],
            stdin=subprocess.DEVNULL,
            stdout=log_fd,
            stderr=log_fd,
            start_new_session=True,
            close_fds=True,
            env=env,
        )
    finally:
        os.close(log_fd)


def _wait_until_ready(proc: subprocess.Popen, deadline: float) -> None:
    """muse-inference サーバーが応答可能になるまで待つ。

    Args:
        proc: 起動したサーバープロセス。
        deadline: ``time.monotonic()`` 基準の待ち合わせ期限。

    Raises:
        RuntimeError: サーバーが待機中に終了した場合。
        TimeoutError: 期限内に応答可能にならなかった場合。
    """
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(
                f"muse-inference が終了しました (exit {proc.returncode})。ログ: {LOG_FILE}\n{_log_tail()}"
            )
        if _is_ready():
            return
        time.sleep(0.3)
    raise TimeoutError(
        f"muse-inference の起動が {START_TIMEOUT_S:.0f} 秒以内に完了しませんでした。ログ: {LOG_FILE}\n{_log_tail()}"
    )


def _ensure_server() -> None:
    """muse-inference サーバーが起動していなければ起動し、応答可能になるまで待つ。

    Raises:
        RuntimeError: サーバーの起動に失敗した場合。
        TimeoutError: 起動が期限内に完了しなかった場合。
    """
    if _is_ready():
        return
    deadline = time.monotonic() + START_TIMEOUT_S
    while True:
        if _is_ready():
            return
        if _acquire_lock():
            try:
                if _is_ready():
                    return
                proc = _spawn_server()
                _record_owner(proc.pid)
                _wait_until_ready(proc, deadline)
                return
            finally:
                _release_lock()
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"muse-inference の起動待ちが {START_TIMEOUT_S:.0f} 秒を超えました。ログ: {LOG_FILE}\n{_log_tail()}"
            )
        time.sleep(0.3)


def _on_pre_request(
    base_url: str = "",
    provider: str = "",
    api_request_id: str = "",
    session_id: str = "",
    **_kwargs: Any,
) -> None:
    """API リクエスト直前にサーバーを起動し、実行中として記録する。

    Args:
        base_url: リクエスト先のベース URL。
        provider: プロバイダ名。
        api_request_id: リクエスト ID。
        session_id: セッション ID。
    """
    if not _is_target(base_url, provider):
        return
    key = _request_key(api_request_id, session_id)
    _mark_active(key)
    try:
        _ensure_server()
    except Exception as exc:
        logger.warning("muse-inference の起動に失敗しました: %s", exc)
        _release_active(key)


def _on_post_request(
    base_url: str = "",
    provider: str = "",
    api_request_id: str = "",
    session_id: str = "",
    **_kwargs: Any,
) -> None:
    """API リクエスト完了・失敗時に実行中記録を解除する。

    Args:
        base_url: リクエスト先のベース URL。
        provider: プロバイダ名。
        api_request_id: リクエスト ID。
        session_id: セッション ID。
    """
    if not _is_target(base_url, provider):
        return
    _release_active(_request_key(api_request_id, session_id))


def register(ctx: Any) -> None:
    """Hermes プラグインとしてフックを登録する。

    Args:
        ctx: Hermes のプラグインコンテキスト。
    """
    ctx.register_hook("pre_api_request", _on_pre_request)
    ctx.register_hook("post_api_request", _on_post_request)
    ctx.register_hook("api_request_error", _on_post_request)
    ctx.register_hook("pre_auxiliary_call", _on_pre_request)
    ctx.register_hook("post_auxiliary_call", _on_post_request)
