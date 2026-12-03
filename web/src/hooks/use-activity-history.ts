import { useEffect, useMemo, useState } from "react"

import { POLL_INTERVAL_MS } from "@/hooks/use-keystone-data"
import { historyUrl, localHistory } from "@/lib/activity-history"
import type { HistoryCategory, HistoryPage, HistoryRange } from "@/lib/activity-history"
import { toFeedItem } from "@/lib/derive"
import type { FeedItem } from "@/lib/derive"
import type { KeystoneStatus } from "@/lib/types"

export function useActivityHistory(
  local: boolean, feed: FeedItem[], cameras: KeystoneStatus["cameras"], now: number, live: boolean,
) {
  const [recentOnly, setRecentOnly] = useState(false)
  const useLocalEvents = local || recentOnly
  const [range, selectRange] = useState<HistoryRange>("24h")
  const [category, selectCategory] = useState<HistoryCategory>("all")
  const [query, editQuery] = useState("")
  const [cursors, setCursors] = useState<string[]>([])
  const cursor = cursors.at(-1) ?? null
  const url = historyUrl(range, category, query, cursor)
  const [result, setResult] = useState<{ url: string; range: HistoryRange; page: HistoryPage } | null>(null)
  const [failedUrl, setFailedUrl] = useState<string | null>(null)
  const [refreshKey, setRefreshKey] = useState(0)
  const refresh = () => setRefreshKey((key) => key + 1)

  useEffect(() => {
    if (useLocalEvents) return
    let disposed = false
    let pollTimer: number | undefined
    let pending: AbortController | null = null
    const load = async () => {
      if (disposed || pending) return
      window.clearTimeout(pollTimer)
      const controller = new AbortController()
      pending = controller
      const timeout = window.setTimeout(() => controller.abort(), 8000)
      try {
        const response = await fetch(url, { signal: controller.signal, cache: "no-store" })
        if (response.status === 404) {
          if (!disposed) setRecentOnly(true)
          return
        }
        if (!response.ok) throw new Error(String(response.status))
        const page = (await response.json()) as HistoryPage
        if (!disposed) {
          setResult({ url, range, page })
          setFailedUrl(null)
        }
      } catch {
        if (!disposed) setFailedUrl(url)
      } finally {
        window.clearTimeout(timeout)
        pending = null
        if (!disposed && live && !cursor && document.visibilityState === "visible") {
          pollTimer = window.setTimeout(load, POLL_INTERVAL_MS)
        }
      }
    }
    const onVisibility = () => {
      if (document.visibilityState === "visible" && live && !cursor) void load()
      else window.clearTimeout(pollTimer)
    }
    // Coalesce search keystrokes before running the full-range query.
    const initialTimer = window.setTimeout(load, query.trim() ? 180 : 0)
    document.addEventListener("visibilitychange", onVisibility)
    return () => {
      disposed = true
      window.clearTimeout(initialTimer)
      pending?.abort()
      window.clearTimeout(pollTimer)
      document.removeEventListener("visibilitychange", onVisibility)
    }
  }, [useLocalEvents, url, range, live, cursor, query, refreshKey])

  const page = useMemo(() => {
    if (useLocalEvents) return localHistory(feed, now, range, category, query, cursor)
    if (!result || result.url !== url) return null
    return { ...result.page, items: result.page.items.map((item, index) => toFeedItem(item, cameras, index)) }
  }, [useLocalEvents, feed, now, range, category, query, cursor, result, url, cameras])

  return {
    page,
    counts: page?.counts ?? (result?.range === range ? result.page.counts : null),
    cameraCounts: result?.range === range ? result.page.cameraCounts : null,
    error: !useLocalEvents && failedUrl === url,
    recentOnly,
    range, category, query,
    setRange: (value: HistoryRange) => { selectRange(value); setCursors([]) },
    setCategory: (value: HistoryCategory) => { selectCategory(value); setCursors([]) },
    setQuery: (value: string) => { editQuery(value); setCursors([]) },
    hasPrevious: Boolean(cursor),
    previous: () => setCursors((pages) => pages.slice(0, -1)),
    next: () => { if (page?.nextCursor) setCursors([...cursors, page.nextCursor]) },
    refresh,
  }
}

export type ActivityHistory = ReturnType<typeof useActivityHistory>
