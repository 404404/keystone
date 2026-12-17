import { useEffect, useRef, useState } from "react"
import type { LucideIcon } from "lucide-react"
import { AudioLines, Captions, ChevronLeft, ChevronRight, CornerDownRight, Package, RectangleHorizontal, Scan, ScanFace, Search, X } from "lucide-react"
import { cn } from "cn"

import { SectionHead } from "@/components/services"
import { SoftBadge } from "@/components/status"
import { Button } from "@/components/ui/button"
import { Empty, EmptyDescription, EmptyHeader, EmptyMedia, EmptyTitle } from "@/components/ui/empty"
import { InputGroup, InputGroupAddon, InputGroupButton, InputGroupInput } from "@/components/ui/input-group"
import { Kbd } from "@/components/ui/kbd"
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group"
import type { ActivityHistory } from "@/hooks/use-activity-history"
import { RANGES } from "@/lib/activity-history"
import type { HistoryCategory, HistoryRange } from "@/lib/activity-history"
import type { FeedItem, KindTone } from "@/lib/derive"
import { audioChip, CATEGORIES, itemKind, uniquePlates } from "@/lib/derive"
import { dayKey, fmtClock, fmtDateTime, fmtDayLabel, fmtInt, fmtLatency, fmtRelative, num } from "@/lib/format"
import { useI18n } from "@/lib/i18n"

export const KIND_META: Record<KindTone, { icon: LucideIcon; tile: string; text: string }> = {
  detection: { icon: Scan, tile: "bg-muted text-foreground", text: "text-foreground" },
  caption: { icon: Captions, tile: "bg-info-soft text-info", text: "text-info" },
  face: { icon: ScanFace, tile: "bg-violet-500/10 text-violet-600 dark:text-violet-400", text: "text-violet-600 dark:text-violet-400" },
  lpr: { icon: RectangleHorizontal, tile: "bg-warning-soft text-warning", text: "text-warning" },
  audio: { icon: AudioLines, tile: "bg-teal-500/10 text-teal-700 dark:text-teal-400", text: "text-teal-700 dark:text-teal-400" },
  package: { icon: Package, tile: "bg-orange-500/10 text-orange-700 dark:text-orange-400", text: "text-orange-700 dark:text-orange-400" },
}

/** Bold-foreground match highlighting (appea.rs), no yellow. */
export function Highlight({ text, query }: { text: string; query: string }) {
  const q = query.trim()
  if (!q) return <>{text}</>
  const lower = text.toLowerCase()
  const needle = q.toLowerCase()
  const parts: React.ReactNode[] = []
  let i = 0
  let hit = lower.indexOf(needle)
  while (hit !== -1) {
    if (hit > i) parts.push(text.slice(i, hit))
    parts.push(
      <mark key={hit} className="bg-transparent font-semibold text-foreground underline decoration-info/50 underline-offset-2">
        {text.slice(hit, hit + q.length)}
      </mark>,
    )
    i = hit + q.length
    hit = lower.indexOf(needle, i)
  }
  if (i < text.length) parts.push(text.slice(i))
  return <>{parts}</>
}

export function EventMedia({ item, size = "md" }: { item: FeedItem; size?: "md" | "lg" }) {
  const kind = itemKind(item)
  const meta = KIND_META[kind.tone]
  const Icon = meta.icon
  const cls = size === "lg" ? "size-24 rounded-lg" : "size-11 rounded-md"
  if (item.thumbnail) {
    return (
      <img
        src={item.thumbnail}
        alt=""
        loading="lazy"
        className={cn(cls, "shrink-0 border bg-muted object-cover")}
      />
    )
  }
  return (
    <div className={cn(cls, "grid shrink-0 place-items-center", meta.tile)} aria-hidden="true">
      <Icon className={size === "lg" ? "size-8" : "size-[18px]"} strokeWidth={1.75} />
    </div>
  )
}

export function PlateBadge({ plate, confidence }: { plate: string; confidence: number }) {
  const { t } = useI18n()
  return (
    <span
      className="inline-flex h-5 items-center gap-1 rounded-[4px] border border-foreground/25 bg-background px-1.5 font-mono text-[11px] font-semibold tracking-wider text-foreground uppercase"
      title={confidence > 0 ? t("OCR confidence {percent}%", { percent: Math.round(confidence * 100) }) : t("License plate")}
    >
      {plate}
      {confidence > 0 && <span className="font-normal tracking-normal text-muted-foreground">{Math.round(confidence * 100)}%</span>}
    </span>
  )
}

export function IdentityBadges({ item }: { item: FeedItem }) {
  const { t } = useI18n()
  return (
    <>
      {(item.identities ?? []).map((id, i) => {
        const name = String(id?.name ?? "").trim()
        if (!name) return null
        const src = String(id?.source ?? "face").toLowerCase()
        if (src === "propagated") {
          return (
            <SoftBadge key={`${name}-${i}`} tone="info" title={id.fromCamera ? t("Propagated from {camera}", { camera: id.fromCamera }) : t("Propagated identity")}>
              <CornerDownRight className="size-3" />
              {name}
            </SoftBadge>
          )
        }
        if (src === "lpr") {
          return (
            <SoftBadge key={`${name}-${i}`} tone="warn" title={t("Vehicle matched by license plate")}>
              {name}
            </SoftBadge>
          )
        }
        const sim = num(id?.similarity)
        return (
          <SoftBadge key={`${name}-${i}`} tone="ok" title={t("Matched by {source}", { source: t(src) }) + (sim > 0 ? ` · ${t("{percent}% similarity", { percent: Math.round(sim * 100) })}` : "")}>
            {name}
          </SoftBadge>
        )
      })}
    </>
  )
}

function EventRow({
  item,
  query,
  now,
  fresh,
  onOpen,
}: {
  item: FeedItem
  query: string
  now: number
  fresh: boolean
  onOpen: () => void
}) {
  const { t, locale } = useI18n()
  const kind = itemKind(item)
  const plates = uniquePlates(item)
  const audio = audioChip(item)
  const transcript = String(item.transcript ?? "").trim()
  const desc = String(item.description ?? "").trim()
  const tags = (Array.isArray(item.tags) ? item.tags : []).map(String).filter(Boolean)
  const rejected = Object.entries(item.faces?.rejectedReasons ?? {})
  const ts = num(item.timestamp)

  return (
    <li>
      <button
        type="button"
        onClick={onOpen}
        className={cn(
          "group grid w-full grid-cols-[auto_minmax(0,1fr)_auto] items-start gap-3.5 px-4 py-3 text-left transition-colors hover:bg-muted/60 focus-visible:bg-muted focus-visible:outline-none sm:gap-4",
          fresh && "animate-arrive",
        )}
      >
        <EventMedia item={item} />
        <div className="min-w-0 space-y-1">
          <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1">
            <span className={cn("text-xs font-medium", KIND_META[kind.tone].text)}>{t(kind.label)}</span>
            <span className="truncate text-sm font-medium">
              <Highlight text={item.cameraName} query={query} />
            </span>
            {plates.map((p) => (
              <PlateBadge key={p.plate} {...p} />
            ))}
            <IdentityBadges item={item} />
            {audio && <SoftBadge tone="warn">{audio}</SoftBadge>}
          </div>
          {transcript ? (
            <p className="line-clamp-2 text-sm text-foreground/90 italic">
              “<Highlight text={transcript} query={query} />”
            </p>
          ) : (
            <p className={cn("line-clamp-2 text-sm", desc ? "text-foreground/90" : "text-muted-foreground")}>
              {desc ? <Highlight text={desc} query={query} /> : t("No description")}
            </p>
          )}
          {(tags.length > 0 || rejected.length > 0) && (
            <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-muted-foreground">
              {tags.length > 0 && (
                <span className="truncate">
                  {tags.slice(0, 8).map((t, i) => (
                    <span key={t}>
                      {i > 0 && <span className="px-1 text-muted-foreground/50">·</span>}
                      <Highlight text={t} query={query} />
                    </span>
                  ))}
                  {tags.length > 8 && <span className="pl-1 text-muted-foreground/70">+{tags.length - 8}</span>}
                </span>
              )}
              {rejected.length > 0 && (
                <span className="text-warning">
                  {t("Face rejected:")} {rejected.map(([k, v]) => `${t(k)} ×${num(v)}`).join(", ")}
                </span>
              )}
            </div>
          )}
        </div>
        <div className="flex flex-col items-end gap-0.5 pt-0.5 text-right">
          <time
            dateTime={ts > 0 && ts <= 8.64e15 ? new Date(ts).toISOString() : undefined}
            title={fmtDateTime(ts, locale)}
            className="font-mono text-xs tabular"
          >
            {fmtClock(ts, locale)}
          </time>
          <span className="text-xs text-muted-foreground tabular">{fmtRelative(ts, now, locale)}</span>
          {num(item.elapsedMs) > 0 && (
            <span className="font-mono text-[11px] text-muted-foreground/80 tabular" title={t("Processing time")}>
              {fmtLatency(item.elapsedMs, locale)}
            </span>
          )}
        </div>
      </button>
    </li>
  )
}

const EMPTY_FEED: FeedItem[] = []

export function Activity({ history, now, onOpen }: {
  history: ActivityHistory
  now: number
  onOpen: (item: FeedItem) => void
}) {
  const { t, locale } = useI18n()
  const { page, range, counts, category, query, setCategory, setQuery } = history
  const feed = page?.items ?? EMPTY_FEED
  const inputRef = useRef<HTMLInputElement>(null)

  // Briefly highlight rows that arrived since the previous poll.
  const [prevFeed, setPrevFeed] = useState(feed)
  const [fresh, setFresh] = useState<Set<string>>(() => new Set())
  if (feed !== prevFeed) {
    const before = new Set(prevFeed.map((f) => f.key))
    setFresh(new Set(feed.filter((f) => !before.has(f.key)).map((f) => f.key)))
    setPrevFeed(feed)
  }

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const target = e.target as HTMLElement | null
      const typing = target?.closest("input, textarea, [contenteditable=true]")
      if (e.key === "/" && !typing && !e.metaKey && !e.ctrlKey) {
        e.preventDefault()
        inputRef.current?.focus()
      }
    }
    window.addEventListener("keydown", onKey)
    return () => window.removeEventListener("keydown", onKey)
  }, [])

  const groups: { key: string; label: string; items: FeedItem[] }[] = []
  for (const item of feed) {
    const ts = num(item.timestamp)
    const key = ts > 0 ? dayKey(ts) : "unknown"
    let g = groups[groups.length - 1]
    if (!g || g.key !== key) {
      g = { key, label: ts > 0 ? fmtDayLabel(ts, now, locale) : "Unknown time", items: [] }
      groups.push(g)
    }
    g.items.push(item)
  }

  const meta = page
    ? page.matched < page.counts.all
      ? t("{matched} of {total} events", { matched: fmtInt(page.matched, locale), total: fmtInt(page.counts.all, locale) })
      : t("{count} events", { count: fmtInt(page.counts.all, locale) })
    : ""

  return (
    <section id="activity" className="scroll-mt-28">
      <SectionHead title={t("Activity")}>
        <div className="flex items-center gap-3">
          {history.fallback === "older-runtime" && <span className="text-xs text-muted-foreground">{t("Recent activity only")}</span>}
          {meta && <span className="text-sm text-muted-foreground tabular">{meta}</span>}
          <select
            aria-label={t("Activity time range")}
            value={range}
            onChange={(e) => history.setRange(e.target.value as HistoryRange)}
            className="h-8 cursor-pointer rounded-md border bg-card px-2 text-sm font-medium"
          >
            {Object.entries(RANGES).map(([key, { label }]) => <option key={key} value={key}>{t(label)}</option>)}
          </select>
        </div>
      </SectionHead>
      <div className="overflow-hidden rounded-lg border bg-card">
        <div className="flex flex-col gap-3 border-b p-3 lg:flex-row lg:items-center lg:justify-between">
          <div className="-mx-3 overflow-x-auto px-3 md:mx-0 md:px-0">
            <ToggleGroup
              type="single"
              variant="outline"
              size="sm"
              value={category}
              onValueChange={(v) => v && setCategory(v as HistoryCategory)}
              aria-label={t("Filter events")}
            >
              {CATEGORIES.map((c) => (
                <ToggleGroupItem key={c.key} value={c.key} className="gap-1.5 px-2.5 text-[13px]">
                  {t(c.label)}
                  <span className="font-mono text-[11px] text-muted-foreground tabular">{counts ? fmtInt(counts[c.key], locale) : "—"}</span>
                </ToggleGroupItem>
              ))}
            </ToggleGroup>
          </div>
          <InputGroup className="h-8 lg:w-64">
            <InputGroupAddon>
              <Search className="size-3.5" />
            </InputGroupAddon>
            <InputGroupInput
              ref={inputRef}
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Escape") {
                  setQuery("")
                  e.currentTarget.blur()
                }
              }}
              id="activity-search"
              name="q"
              autoComplete="off"
              maxLength={512}
              placeholder={t("Search cameras, captions, plates…")}
              aria-label={t("Search events")}
              type="search"
            />
            <InputGroupAddon align="inline-end">
              {query ? (
                <InputGroupButton size="icon-xs" aria-label={t("Clear search")} onClick={() => setQuery("")}>
                  <X />
                </InputGroupButton>
              ) : (
                <Kbd>/</Kbd>
              )}
            </InputGroupAddon>
          </InputGroup>
        </div>

        {history.incomplete && (
          <p role="status" className="border-b px-4 py-3 text-sm text-warning">
            {t("Some activity in this period could not be saved. Event totals may be incomplete.")}
          </p>
        )}
        {history.fallback === "store-unavailable" && (
          <div role="status" className="flex items-center justify-between gap-3 border-b px-4 py-3 text-sm text-warning">
            {t("Saved history is unavailable. Showing recent activity.")}
            <Button size="sm" variant="outline" onClick={history.refresh}>{t("Retry")}</Button>
          </div>
        )}
        {history.error && (
          <div role="status" className="flex items-center justify-between gap-3 border-b px-4 py-3 text-sm text-warning">
            {page ? t("Activity could not refresh. Showing the last update.") : t("Could not load activity history.")}
            <Button size="sm" variant="outline" onClick={history.refresh}>{t("Retry")}</Button>
          </div>
        )}
        {!page ? (
          !history.error && <p role="status" className="py-14 text-center text-sm text-muted-foreground">{t("Loading activity…")}</p>
        ) : feed.length === 0 ? (
          <Empty className="rounded-none py-14">
            <EmptyHeader>
              <EmptyMedia variant="icon">
                <Captions strokeWidth={1.75} />
              </EmptyMedia>
              <EmptyTitle>{page.counts.all ? t("No matching events") : t("No recorded activity in this time range")}</EmptyTitle>
              <EmptyDescription>
                {page.counts.all
                  ? t("Try another category or search term.")
                  : range === "30d"
                    ? t("No events are available for the last 30 days.")
                    : t("Choose a longer range to see earlier events.")}
              </EmptyDescription>
            </EmptyHeader>
          </Empty>
        ) : (
          <div>
            {groups.map((g) => (
              <div key={g.key}>
                <p className="sticky top-14 z-10 border-b bg-card/95 px-4 py-1.5 text-[11.5px] font-medium text-muted-foreground backdrop-blur">
                  {t(g.label)}
                </p>
                <ul className="divide-y">
                  {g.items.map((item) => (
                    <EventRow
                      key={item.key}
                      item={item}
                      query={query}
                      now={now}
                      fresh={fresh.has(item.key)}
                      onOpen={() => onOpen(item)}
                    />
                  ))}
                </ul>
              </div>
            ))}
          </div>
        )}
        {(history.hasPrevious || page?.nextCursor) && (
          <nav aria-label={t("Activity pages")} className="flex justify-end gap-2 border-t px-3 py-2">
            <Button variant="outline" size="sm" disabled={!history.hasPrevious} onClick={history.previous}>
              <ChevronLeft /> {t("Newer events")}
            </Button>
            <Button variant="outline" size="sm" disabled={!page?.nextCursor} onClick={history.next}>
              {t("Older events")} <ChevronRight />
            </Button>
          </nav>
        )}
      </div>
    </section>
  )
}
