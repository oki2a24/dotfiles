// Muse Glimmer 1.5 を OpenCode から初めて使うときに muse-inference サーバーを自動起動し、
// 一定時間リクエストがなければ自動停止するプラグイン。
// 公式 muse-inference の OpenCode 向けプラグインと同じ session_id ヘッダーも設定する。

import { execFile, spawn } from "node:child_process"
import {
  closeSync,
  mkdirSync,
  openSync,
  readFileSync,
  statSync,
  unlinkSync,
  writeFileSync,
} from "node:fs"
import { homedir } from "node:os"
import { join } from "node:path"

const PROVIDER_ID = "muse-inference"
const BIN = join(homedir(), ".local", "bin", "muse-inference")
const LSOF = "/usr/sbin/lsof"
const ORIGIN = "http://127.0.0.1:8000"
const HEALTH_URL = `${ORIGIN}/health`
const MODELS_URL = `${ORIGIN}/v1/models`
const CACHE_DIR = join(homedir(), ".cache", "muse-inference")
const LOG_FILE = join(CACHE_DIR, "serve.log")
const LOCK_FILE = join(CACHE_DIR, "autostart.lock")
const PID_FILE = join(CACHE_DIR, "server.pid")
const START_TIMEOUT_MS = 180_000
const LOCK_STALE_MS = 180_000
const STOP_TIMEOUT_MS = 15_000
const MAX_REQUEST_MS = 60 * 60 * 1000
const DEFAULT_IDLE_TIMEOUT_MS = 5 * 60 * 1000

const configuredIdleTimeout = Number(process.env.MUSE_INFERENCE_IDLE_TIMEOUT_MS)
const IDLE_TIMEOUT_MS =
  Number.isFinite(configuredIdleTimeout) && configuredIdleTimeout >= 0
    ? configuredIdleTimeout
    : DEFAULT_IDLE_TIMEOUT_MS

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms))

let starting
let stopping
let idleTimer
const activeRequests = new Set()

/**
 * muse-inference サーバーが応答可能か確認する。
 * @returns {Promise<boolean>} /health が 200 を返せば true
 */
async function isReady() {
  try {
    const response = await fetch(HEALTH_URL, { signal: AbortSignal.timeout(1500) })
    return response.ok
  } catch {
    return false
  }
}

/**
 * ポート 8000 で待ち受けているのが Muse Glimmer 1.5 の muse-inference か確認する。
 * @returns {Promise<boolean>} muse-inference の /v1/models が応答すれば true
 */
async function isMuseServer() {
  try {
    const response = await fetch(MODELS_URL, { signal: AbortSignal.timeout(1500) })
    if (!response.ok) return false
    const payload = await response.json()
    return (
      Array.isArray(payload?.data) &&
      payload.data.some(
        (entry) =>
          entry?.id === "glimmer_1_5" &&
          entry?.owned_by === "executorch",
      )
    )
  } catch {
    return false
  }
}

/**
 * 起動失敗時の調査用にサーバーログの末尾を返す。
 * @returns {string} ログの末尾（取得できなければ空文字）
 */
function logTail() {
  try {
    return readFileSync(LOG_FILE, "utf8").slice(-4000)
  } catch {
    return ""
  }
}

/**
 * このプラグインが起動したサーバーの PID を保存する。
 * @param {number} pid サーバープロセスの PID
 */
function writeOwnerPid(pid) {
  mkdirSync(CACHE_DIR, { recursive: true })
  writeFileSync(PID_FILE, String(pid))
}

/**
 * このプラグインが起動したサーバーの PID を読み出す。
 * @returns {number | undefined} 保存された PID
 */
function readOwnerPid() {
  try {
    const pid = Number(readFileSync(PID_FILE, "utf8").trim())
    return Number.isInteger(pid) && pid > 0 ? pid : undefined
  } catch {
    return undefined
  }
}

/**
 * 保存したサーバー PID ファイルを削除する。
 */
function removeOwnerPid() {
  try {
    unlinkSync(PID_FILE)
  } catch {
    // 既に削除されていれば無視する
  }
}

/**
 * muse-inference serve をバックグラウンドで起動する。
 * @returns {{ child: import("node:child_process").ChildProcess, getSpawnError: () => Error | undefined }} 起動したプロセスとエラー取得関数
 */
function spawnServer() {
  mkdirSync(CACHE_DIR, { recursive: true })
  const logFD = openSync(LOG_FILE, "a")
  try {
    let spawnError
    const child = spawn(BIN, ["serve", "--host", "127.0.0.1", "--port", "8000"], {
      detached: true,
      stdio: ["ignore", logFD, logFD],
      env: {
        ...process.env,
        PATH: `${join(homedir(), ".local", "bin")}:${process.env.PATH ?? ""}`,
      },
    })
    child.once("error", (error) => {
      spawnError = error
    })
    if (child.pid) writeOwnerPid(child.pid)
    child.unref()
    return { child, getSpawnError: () => spawnError }
  } finally {
    closeSync(logFD)
  }
}

/**
 * muse-inference サーバーが応答可能になるまで待つ。
 * @param {{ child: import("node:child_process").ChildProcess, getSpawnError: () => Error | undefined }} handle 起動したプロセス
 */
async function waitUntilReady(handle) {
  const deadline = Date.now() + START_TIMEOUT_MS
  while (Date.now() < deadline) {
    if (await isReady()) return
    const spawnError = handle.getSpawnError?.()
    if (spawnError) {
      removeOwnerPid()
      throw new Error(`muse-inference の起動に失敗しました: ${spawnError.message}`)
    }
    if (handle.child.exitCode !== null) {
      removeOwnerPid()
      throw new Error(
        `muse-inference が終了しました (exit ${handle.child.exitCode})。ログ: ${LOG_FILE}\n${logTail()}`,
      )
    }
    await sleep(300)
  }
  throw new Error(
    `muse-inference の起動が ${START_TIMEOUT_MS / 1000} 秒以内に完了しませんでした。ログ: ${LOG_FILE}\n${logTail()}`,
  )
}

/**
 * 複数のリクエストやプロセスから起動処理が重複しないようロックを取得する。
 * @returns {boolean} ロックを取得できれば true
 */
function acquireLock() {
  mkdirSync(CACHE_DIR, { recursive: true })
  try {
    const fd = openSync(LOCK_FILE, "wx")
    writeFileSync(fd, JSON.stringify({ pid: process.pid, startedAt: Date.now() }))
    closeSync(fd)
    return true
  } catch (error) {
    if (error?.code !== "EEXIST") throw error
    try {
      if (Date.now() - statSync(LOCK_FILE).mtimeMs > LOCK_STALE_MS) unlinkSync(LOCK_FILE)
    } catch {
      // 別プロセスが同時に削除した場合は無視する
    }
    return false
  }
}

/**
 * muse-inference サーバーが起動していなければ起動し、応答可能になるまで待つ。
 */
async function ensureServer() {
  if (stopping) await stopping
  if (await isReady()) return
  if (!starting) {
    starting = (async () => {
      try {
        while (true) {
          if (await isReady()) return
          if (!acquireLock()) {
            await sleep(300)
            continue
          }
          try {
            if (await isReady()) return
            const handle = spawnServer()
            await waitUntilReady(handle)
            return
          } finally {
            try {
              unlinkSync(LOCK_FILE)
            } catch {
              // 既に削除されていれば無視する
            }
          }
        }
      } finally {
        starting = undefined
      }
    })()
  }
  return starting
}

/**
 * ポート 8000 を待ち受けているプロセスの PID を取得する。
 * @returns {Promise<number[]>} 待ち受け中の PID 一覧
 */
function findListenerPids() {
  return new Promise((resolve) => {
    execFile(
      LSOF,
      ["-tiTCP:8000", "-sTCP:LISTEN"],
      { timeout: 3000 },
      (error, stdout) => {
        if (error) {
          resolve([])
          return
        }
        const pids = stdout
          .split(/\s+/)
          .map((value) => Number(value))
          .filter((value) => Number.isInteger(value) && value > 0)
        resolve(pids)
      },
    )
  })
}

/**
 * このプラグインが起動した muse-inference サーバーを停止する。
 */
async function stopServer() {
  const ownerPid = readOwnerPid()
  if (!ownerPid) return
  const pids = await findListenerPids()
  if (!pids.includes(ownerPid) || !(await isMuseServer())) {
    removeOwnerPid()
    return
  }
  try {
    process.kill(ownerPid, "SIGTERM")
  } catch (error) {
    if (error?.code !== "ESRCH") throw error
    removeOwnerPid()
    return
  }
  const deadline = Date.now() + STOP_TIMEOUT_MS
  while (Date.now() < deadline) {
    if (!(await isReady())) {
      removeOwnerPid()
      return
    }
    await sleep(300)
  }
  try {
    process.kill(ownerPid, "SIGKILL")
  } catch {
    // 既に終了していれば無視する
  }
  removeOwnerPid()
}

/**
 * 予約済みのアイドル停止タイマーを解除する。
 */
function clearIdleTimer() {
  if (!idleTimer) return
  clearTimeout(idleTimer)
  idleTimer = undefined
}

/**
 * アイドル停止タイマーをセットし直す。
 */
function scheduleIdleStop() {
  clearIdleTimer()
  if (IDLE_TIMEOUT_MS <= 0) return
  idleTimer = setTimeout(() => {
    idleTimer = undefined
    void handleIdleTimeout()
  }, IDLE_TIMEOUT_MS)
  idleTimer.unref?.()
}

/**
 * アイドル時間に達したらサーバーを停止する。実行中のリクエストがあれば再待機する。
 */
async function handleIdleTimeout() {
  if (activeRequests.size > 0) {
    scheduleIdleStop()
    return
  }
  if (stopping) {
    await stopping
    return
  }
  stopping = stopServer()
    .catch((error) => {
      console.error("[muse-inference] アイドル停止に失敗しました:", error)
    })
    .finally(() => {
      stopping = undefined
    })
  await stopping
}

/**
 * リクエスト追跡用のトークンを作成する。
 * @param {{ sessionID: string, kind: string }} event フックイベント
 * @returns {{ key: string, sessionID: string, kind: string, responseSeen: boolean, safetyTimer: ReturnType<typeof setTimeout> }} 追跡トークン
 */
function addRequestToken(event) {
  const token = {
    key: `${event.sessionID}:${event.kind}`,
    sessionID: event.sessionID,
    kind: event.kind,
    responseSeen: false,
    safetyTimer: undefined,
  }
  token.safetyTimer = setTimeout(() => releaseToken(token), MAX_REQUEST_MS)
  token.safetyTimer.unref?.()
  activeRequests.add(token)
  return token
}

/**
 * 追跡トークンを解放し、最初のリクエストが終わったらアイドルタイマーを開始する。
 * @param {ReturnType<typeof addRequestToken>} token 追跡トークン
 */
function releaseToken(token) {
  if (!activeRequests.delete(token)) return
  clearTimeout(token.safetyTimer)
  if (activeRequests.size === 0) scheduleIdleStop()
}

/**
 * レスポンスのセッションと種別に対応する未応答のトークンを探す。
 * @param {string} sessionID セッション ID
 * @param {string} kind リクエスト種別
 * @returns {ReturnType<typeof addRequestToken> | undefined} 対応するトークン
 */
function findToken(sessionID, kind) {
  for (const token of activeRequests) {
    if (token.sessionID === sessionID && token.kind === kind && !token.responseSeen) {
      return token
    }
  }
  return undefined
}

/**
 * レスポンスボディの読み取り完了または中断時にトークンを解放するストリームで包む。
 * @param {ReadableStream} body 元のレスポンスボディ
 * @param {() => void} onDone 完了・エラー・キャンセル時の処理
 * @returns {ReadableStream} 追跡用ストリーム
 */
function trackBody(body, onDone) {
  const reader = body.getReader()
  let finished = false
  const finish = () => {
    if (finished) return
    finished = true
    onDone()
  }
  return new ReadableStream({
    async pull(controller) {
      try {
        const result = await reader.read()
        if (result.done) {
          finish()
          controller.close()
        } else {
          controller.enqueue(result.value)
        }
      } catch (error) {
        finish()
        controller.error(error)
      }
    },
    async cancel(reason) {
      finish()
      try {
        await reader.cancel(reason)
      } catch {
        // 元ストリームの終了エラーは無視する
      }
    },
  })
}

export default {
  id: "muse-inference.autostart",
  async setup(ctx) {
    await ctx.session.hook(
      "model.request",
      async (event) => {
        clearIdleTimer()
        // 公式プラグインと同じく、キャッシュ親和性とステートフルなセッション分離のためのヘッダーを付ける
        event.headers.session_id = `${event.sessionID}:${event.kind}`
        await ensureServer()
        addRequestToken(event)
      },
      { providerID: PROVIDER_ID },
    )

    await ctx.session.hook(
      "http.response",
      (event) => {
        const token = findToken(event.sessionID, event.kind)
        if (!token) return
        token.responseSeen = true
        const response = event.response
        if (!response.body) {
          releaseToken(token)
          return
        }
        const body = trackBody(response.body, () => releaseToken(token))
        event.response = new Response(body, {
          status: response.status,
          statusText: response.statusText,
          headers: response.headers,
        })
      },
      { providerID: PROVIDER_ID },
    )

    await ctx.session.hook(
      "retry",
      (event) => {
        for (const token of [...activeRequests]) {
          if (
            token.sessionID === event.sessionID &&
            token.kind === event.kind &&
            !token.responseSeen
          ) {
            releaseToken(token)
          }
        }
      },
      { providerID: PROVIDER_ID },
    )

    await ctx.session.hook("experimental.idle", (event) => {
      for (const token of [...activeRequests]) {
        if (token.sessionID === event.sessionID && !token.responseSeen) {
          releaseToken(token)
        }
      }
    })
  },
}
