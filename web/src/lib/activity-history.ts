import { countCategories, matchesSearch } from "@/lib/derive"
import type { Category, FeedItem } from "@/lib/derive"
import type { FeedEvent } from "@/lib/types"

export const RANGES = {
  "1h": { label: "Last hour", hours: 1 },
  "24h": { label: "Last 24 hours", hours: 24 },
  "7d": { label: "Last 7 days", hours: 168 },
  "30d": { label: "Last 30 days", hours: 720 },
} as const
export type HistoryRange = keyof typeof RANGES
export type HistoryCategory = Category | "all"
export const PAGE_SIZE = 50

export interface HistoryPage<T = FeedEvent> {
  items: T[]
  counts: Record<HistoryCategory, number>
  cameraCounts: Record<string, number>
  matched: number
  nextCursor: string | null
  incomplete?: boolean
}

export function historyUrl(range: HistoryRange, category: HistoryCategory, query: string, cursor: string | null) {
  const params = new URLSearchParams({ range, limit: String(PAGE_SIZE) })
  if (category !== "all") params.set("category", category)
  if (query.trim()) params.set("q", query.trim())
  if (cursor) params.set("cursor", cursor)
  return `api/history?${params}`
}

/** Static snapshots and the animated demo can browse only their embedded events. */
export function localHistory(
  feed: FeedItem[], now: number, range: HistoryRange, category: HistoryCategory, query: string, cursor: string | null,
): HistoryPage<FeedItem> {
  const start = now - RANGES[range].hours * 3_600_000
  const within = feed.filter(({ timestamp }) => timestamp != null && timestamp >= start && timestamp <= now)
  const matches = within.filter((item) => (category === "all" || item.categories.includes(category)) && matchesSearch(item, query))
  const offset = Number(cursor ?? 0)
  return {
    items: matches.slice(offset, offset + PAGE_SIZE),
    counts: countCategories(within),
    cameraCounts: {},
    matched: matches.length,
    nextCursor: offset + PAGE_SIZE < matches.length ? String(offset + PAGE_SIZE) : null,
  }
}
