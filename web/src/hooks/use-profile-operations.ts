import { useEffect, useRef, useState } from "react"

import type { ProfileApplyResult } from "@/components/cameras"

type Operation = {
  id: string | null
  status: "waiting" | "unconfirmed" | "succeeded" | "failed"
  phase?: string
  error?: string
  reason?: "session" | "denied" | "network" | "missing" | "timeout"
  startedAt: number
  result?: ProfileApplyResult
}

type Operations = Record<string, Operation>
const STORAGE_KEY = "keystone.profile-operations.v1"
const OPERATION_WAIT_MS = 240_000

function restoreOperations(): Operations {
  try {
    const saved = JSON.parse(window.sessionStorage.getItem(STORAGE_KEY) ?? "{}") as Operations
    return Object.fromEntries(Object.entries(saved).filter(([device, op]) =>
      /^[a-zA-Z0-9_-]{1,64}$/.test(device) && op &&
      (op.id === null || /^[0-9a-f]{32}$/.test(op.id)) &&
      (op.status === "waiting" || op.status === "unconfirmed") && Number.isFinite(op.startedAt),
    ))
  } catch {
    return {}
  }
}

/** Track accepted operations independently of the settings form and login dialog. */
export function useProfileOperations(authenticated: boolean, expireSession: () => void, refresh: () => Promise<void>) {
  const [operations, setOperations] = useState<Operations>(restoreOperations)
  const callbacks = useRef({ expireSession, refresh })
  useEffect(() => { callbacks.current = { expireSession, refresh } }, [expireSession, refresh])

  useEffect(() => {
    try {
      const pending = Object.fromEntries(Object.entries(operations).filter(([, op]) =>
        op.status === "waiting" || op.status === "unconfirmed",
      ))
      window.sessionStorage.setItem(STORAGE_KEY, JSON.stringify(pending))
    } catch { /* The in-memory operation remains usable. */ }
  }, [operations])

  useEffect(() => {
    if (!authenticated) return
    setOperations((previous) => {
      let changed = false
      const next = { ...previous }
      for (const [device, op] of Object.entries(previous)) {
        if (op.id && op.status === "unconfirmed" && op.reason === "session") {
          next[device] = { id: op.id, status: "waiting", startedAt: Date.now() }
          changed = true
        }
      }
      return changed ? next : previous
    })
  }, [authenticated])

  useEffect(() => {
    if (!authenticated) return
    const pending = Object.entries(operations).filter(([, op]) => op.id && op.status === "waiting")
    if (!pending.length) return
    const controller = new AbortController()
    const timer = window.setTimeout(() => {
      void Promise.all(pending.map(async ([device, op]) => {
        let next: Operation
        try {
          const response = await fetch(`api/analysis/profile/operations/${op.id}`, {
            cache: "no-store", headers: { "X-Keystone-Read": "1" },
            signal: AbortSignal.any([controller.signal, AbortSignal.timeout(10_000)]),
          })
          if (response.status === 401) {
            next = { ...op, status: "unconfirmed", reason: "session" }
          } else if (!response.ok) {
            next = { ...op, status: "unconfirmed", reason: response.status === 404 ? "missing" : "denied" }
          } else {
            const body = await response.json() as { status?: string; phase?: string; error?: string; result?: ProfileApplyResult }
            if (body.status === "succeeded" && body.result) {
              await callbacks.current.refresh()
              next = { ...op, status: "succeeded", phase: "complete", result: body.result }
            } else if (body.status === "failed") {
              await callbacks.current.refresh()
              next = { ...op, status: "failed", error: typeof body.error === "string" && /^[a-z][a-z0-9_]{1,79}$/.test(body.error) ? body.error : "analysis_profile_operation_failed" }
            } else if (body.status === "queued" || body.status === "running") {
              next = Date.now() - op.startedAt >= OPERATION_WAIT_MS
                ? { ...op, status: "unconfirmed", reason: "timeout" }
                : { ...op, phase: body.phase ?? body.status }
            } else {
              next = { ...op, status: "unconfirmed", reason: "missing" }
            }
          }
        } catch {
          if (controller.signal.aborted) return null
          next = { ...op, status: "unconfirmed", reason: "network" }
        }
        return { device, op, next }
      })).then((results) => {
        if (controller.signal.aborted) return
        setOperations((previous) => {
          const updated = { ...previous }
          for (const item of results) {
            if (item && previous[item.device]?.id === item.op.id && previous[item.device]?.status === "waiting") {
              updated[item.device] = item.next
            }
          }
          return updated
        })
        if (results.some((item) => item?.next.reason === "session")) callbacks.current.expireSession()
      })
    }, 1500)
    return () => { window.clearTimeout(timer); controller.abort() }
  }, [authenticated, operations])

  useEffect(() => {
    const reconnect = () => setOperations((previous) => {
      let changed = false
      const next = { ...previous }
      for (const [device, op] of Object.entries(previous)) {
        if (op.id && op.status === "unconfirmed" && op.reason === "network") {
          next[device] = { id: op.id, status: "waiting", startedAt: Date.now() }
          changed = true
        }
      }
      return changed ? next : previous
    })
    window.addEventListener("online", reconnect)
    return () => window.removeEventListener("online", reconnect)
  }, [])

  function track(device: string, id: string | null) {
    setOperations((previous) => ({ ...previous, [device]: {
      id, status: id ? "waiting" : "unconfirmed", reason: id ? undefined : "network", startedAt: Date.now(),
    } }))
  }

  function retry(device: string) {
    setOperations((previous) => {
      const op = previous[device]
      if (!op?.id || op.status !== "unconfirmed") return previous
      return { ...previous, [device]: { id: op.id, status: "waiting", startedAt: Date.now() } }
    })
  }

  async function dismiss(device: string) {
    await callbacks.current.refresh()
    setOperations((previous) => {
      const next = { ...previous }
      delete next[device]
      return next
    })
  }

  return { operations, track, retry, dismiss }
}

export type ProfileOperation = Operation
export type ProfileOperationsController = ReturnType<typeof useProfileOperations>
