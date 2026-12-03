import { describe, expect, it } from "vitest"

import { historyUrl, localHistory, PAGE_SIZE } from "@/lib/activity-history"
import { mergeFeed, toFeedItem } from "@/lib/derive"

const now = Date.UTC(2026, 11, 2, 21)
const hour = 3_600_000
const snapshots = [
  { historyId: 4, timestamp: now, kind: "detection", cameraId: "cam", eventId: "shared" },
  { historyId: 3, timestamp: now - hour, kind: "caption", cameraId: "cam", eventId: "shared" },
  { historyId: 2, timestamp: now - 25 * hour, kind: "caption", cameraName: "Patio" },
  { historyId: 1, timestamp: now - 31 * 24 * hour, kind: "stt" },
].map((event, i) => toFeedItem(event, { cam: "Garage" }, i))

describe("activity history", () => {
  it("applies the time window before searching and counting categories", () => {
    const page = localHistory(snapshots, now, "1h", "caption", "garage", null)
    expect(page.items.map((item) => item.key)).toEqual(["3"])
    expect(page.counts).toMatchObject({ all: 2, caption: 1, detection: 1 })
    expect(localHistory(snapshots, now, "24h", "all", "patio", null).matched).toBe(0)
    expect(localHistory(snapshots, now, "7d", "all", "patio", null).matched).toBe(1)
    expect(localHistory(snapshots, now, "30d", "all", "", null).matched).toBe(3)
  })

  it("keeps distinct records from the same Protect event", () => {
    const first = toFeedItem({ eventId: "same", kind: "caption", historyId: 14 }, {}, 0)
    const second = toFeedItem({ ...first, historyId: 15 }, {}, 0)
    expect(first.key).not.toEqual(second.key)
  })

  it("counts the full recent feed when saved history is unavailable", () => {
    const recent = Array.from({ length: 100 }, (_, i) => ({
      kind: "caption", cameraId: "cam", eventId: "same", timestamp: now - i,
    }))
    // Each ring carries an identical copy of the most recent completed job.
    const feed = mergeFeed(recent, [recent[0]], {})
    const page = localHistory(feed, now, "24h", "all", "", null)
    expect(page.counts.all).toBe(100)
    expect(page.items).toHaveLength(PAGE_SIZE)
  })

  it("paginates rows without truncating totals", () => {
    const feed = Array.from({ length: PAGE_SIZE + 3 }, (_, i) => toFeedItem({ historyId: i, timestamp: now - i }, {}, i))
    const page = localHistory(feed, now, "1h", "all", "", null)
    expect(page.items).toHaveLength(PAGE_SIZE)
    expect(page.matched).toBe(feed.length)
    const older = localHistory(feed, now, "1h", "all", "", page.nextCursor)
    expect(older.items).toEqual(feed.slice(PAGE_SIZE))
    expect(older.nextCursor).toBeNull()
  })

  it("encodes filters and the opaque cursor for the history API", () => {
    const url = new URL(historyUrl("7d", "lpr", " X&Z ", "+/="), "https://example.org/")
    expect(url.pathname).toBe("/api/history")
    expect(Object.fromEntries(url.searchParams)).toEqual({
      range: "7d", limit: String(PAGE_SIZE), q: "X&Z", category: "lpr", cursor: "+/=",
    })
  })
})
