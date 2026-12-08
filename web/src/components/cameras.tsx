import type { LucideIcon } from "lucide-react"
import { useState } from "react"
import { AudioLines, Car, Cctv, Package, PawPrint, RefreshCw, RectangleHorizontal, ScanFace, User } from "lucide-react"
import { cn } from "cn"

import { SectionHead } from "@/components/services"
import { SoftBadge, StatusDot } from "@/components/status"
import { Button } from "@/components/ui/button"
import { Empty, EmptyDescription, EmptyHeader, EmptyMedia, EmptyTitle } from "@/components/ui/empty"
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table"
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip"
import type { HistoryRange } from "@/lib/activity-history"
import { RANGES } from "@/lib/activity-history"
import type { CameraView, DetectionKey } from "@/lib/derive"
import type { OnvifProfileDiscovery, OnvifVideoParameters } from "@/lib/types"
import { cameraTotals } from "@/lib/derive"
import { fmtBytes, fmtInt, fmtShortDateTime } from "@/lib/format"

const DETECTION_META: Record<DetectionKey, { icon: LucideIcon; label: string }> = {
  person: { icon: User, label: "Person" },
  vehicle: { icon: Car, label: "Vehicle" },
  animal: { icon: PawPrint, label: "Animal" },
  face: { icon: ScanFace, label: "Face" },
  licensePlate: { icon: RectangleHorizontal, label: "License plate" },
  package: { icon: Package, label: "Package" },
}

function DetectionIcons({ cam }: { cam: CameraView }) {
  return (
    <div className="flex flex-wrap items-center gap-1">
      {cam.detections.map(({ key, count }) => {
        const meta = DETECTION_META[key]
        const Icon = meta.icon
        return (
          <Tooltip key={key}>
            <TooltipTrigger asChild>
              <span
                className={cn(
                  "inline-flex h-6 items-center gap-1 rounded-md border bg-background px-1.5 text-muted-foreground",
                  count > 0 && "border-info/30 bg-info-soft text-info",
                )}
              >
                <Icon className="size-3.5" strokeWidth={1.75} />
                {count > 0 && <span className="font-mono text-[11px] tabular">{fmtInt(count)}</span>}
              </span>
            </TooltipTrigger>
            <TooltipContent>
              {meta.label}
              {count > 0 ? ` · ${fmtInt(count)} detected` : ""}
            </TooltipContent>
          </Tooltip>
        )
      })}
      {cam.audio.length > 0 && (
        <Tooltip>
          <TooltipTrigger asChild>
            <span className="inline-flex h-6 items-center gap-1 rounded-md border bg-background px-1.5 text-muted-foreground">
              <AudioLines className="size-3.5" strokeWidth={1.75} />
              <span className="text-[11px]">{cam.audio.length}</span>
            </span>
          </TooltipTrigger>
          <TooltipContent>Audio: {cam.audio.join(", ")}</TooltipContent>
        </Tooltip>
      )}
    </div>
  )
}

function Channels({ cam }: { cam: CameraView }) {
  return (
    <div className="flex flex-wrap gap-1">
      {cam.channels.map((ch) => (
        <Tooltip key={ch.name}>
          <TooltipTrigger asChild>
            <span
              className={cn(
                "inline-flex h-6 items-center gap-1.5 rounded-md border bg-background px-2 font-mono text-[11px]",
                !ch.connected && "text-muted-foreground",
              )}
            >
              <StatusDot tone={ch.connected ? "ok" : "off"} />
              {ch.name}
            </span>
          </TooltipTrigger>
          <TooltipContent>
            {ch.connected ? "Streaming" : "Idle"} · {fmtBytes(ch.bytes)} relayed
            <span className="block font-mono opacity-70">{ch.stream}</span>
          </TooltipContent>
        </Tooltip>
      ))}
    </div>
  )
}

const STATE_COPY = { live: "All channels streaming", partial: "Some channels idle", idle: "Not streaming" }

function videoParameters(video?: OnvifVideoParameters | null) {
  if (!video) return "Not observed"
  const resolution = video.width && video.height ? `${video.width}×${video.height}` : "—"
  const details: (string | null)[] = [(video.codec ?? video.encoding)?.toUpperCase() ?? null, resolution, video.fps ? `${video.fps} fps` : null]
  if (video.bitrateKbps) details.push(`${fmtInt(video.bitrateKbps)} kb/s`)
  if (typeof video.audio === "boolean") details.push(video.audio ? "audio" : "no audio")
  return details.filter(Boolean).join(" · ")
}

const DISCOVERY_LABEL: Record<NonNullable<OnvifProfileDiscovery["status"]>, string> = {
  not_requested: "Not refreshed",
  discovering: "Discovering profiles…",
  ready: "Profiles verified · paired stream observed",
  partial: "Profiles found · some probes unavailable",
  no_verified_profiles: "No same-source profiles verified",
  unavailable: "Discovery unavailable",
}

function ProfileDiscovery({ camera, refresh }: {
  camera: CameraView
  refresh?: (deviceId: string) => Promise<void>
}) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState("")
  const discovery = camera.profileDiscovery
  const status = discovery?.status ?? "not_requested"
  const label = DISCOVERY_LABEL[status] ?? "Discovery unavailable"

  async function refreshProfiles() {
    if (!refresh || busy) return
    setBusy(true)
    setError("")
    try {
      await refresh(camera.id)
    } catch {
      setError("Refresh failed. Check Dashboard access and camera reachability.")
    } finally {
      setBusy(false)
    }
  }

  return (
    <details className="mt-1.5 text-[11px]">
      <summary className="w-fit cursor-pointer text-muted-foreground hover:text-foreground">
        ONVIF profiles{discovery?.profiles?.length ? ` · ${discovery.profiles.length}` : ""}
      </summary>
      <div className="mt-2 max-w-[38rem] space-y-2 rounded-md border bg-muted/20 p-3 text-xs">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <span className="text-muted-foreground">{busy ? "Refreshing profiles…" : label}</span>
          <Button type="button" variant="outline" size="xs" disabled={!refresh || busy} onClick={() => void refreshProfiles()}>
            <RefreshCw className={cn("size-3", busy && "animate-spin")} />
            Refresh profiles
          </Button>
        </div>
        {discovery?.lastRefresh && (
          <p className="text-[11px] text-muted-foreground">
            Last refresh: {fmtShortDateTime(Date.parse(discovery.lastRefresh))}
          </p>
        )}
        {error && <p className="text-destructive">{error}</p>}
        <div className="grid gap-2 sm:grid-cols-2">
          <div className="rounded border bg-background p-2">
            <p className="mb-1 text-[10px] font-medium uppercase tracking-wide text-muted-foreground">Protect declared stream</p>
            <p>{videoParameters(discovery?.protectDeclared)}</p>
            {!discovery?.protectDeclared?.encoding && <p className="mt-1 text-[10px] text-muted-foreground">Codec and bitrate were not supplied in the pairing message.</p>}
          </div>
          <div className="rounded border bg-background p-2">
            <p className="mb-1 text-[10px] font-medium uppercase tracking-wide text-muted-foreground">Observed paired stream</p>
            <p>{videoParameters(discovery?.observedPaired)}</p>
            {discovery?.observedPaired?.sampleSeconds && (
              <p className="mt-1 text-[10px] text-muted-foreground">Measured over {discovery.observedPaired.sampleSeconds}s from the shared reader.</p>
            )}
          </div>
        </div>
        {discovery?.profiles?.length ? (
          <div className="divide-y rounded border bg-background">
            {discovery.profiles.map((profile) => (
              <div key={profile.token} className="grid gap-1 p-2 sm:grid-cols-[minmax(8rem,1fr)_2fr]">
                <div className="min-w-0">
                  <p className="truncate font-medium">{profile.name}</p>
                  <p className="truncate font-mono text-[10px] text-muted-foreground">{profile.token}</p>
                </div>
                <div>
                  <p><span className="text-muted-foreground">Declared:</span> {videoParameters({
                    codec: profile.encoding,
                    width: profile.width,
                    height: profile.height,
                    fps: profile.fps,
                    bitrateKbps: profile.bitrateKbps,
                    audio: profile.audio,
                  })}</p>
                  <p><span className="text-muted-foreground">Observed:</span> {videoParameters(profile.observed)}</p>
                </div>
              </div>
            ))}
          </div>
        ) : (
          <p className="text-muted-foreground">
            {status === "not_requested" || status === "discovering"
              ? "Refresh to query the paired camera's ONVIF Media service."
              : "No profile was verified against the paired video source. Authentication, reachability, or source-token matching may have failed."}
          </p>
        )}
      </div>
    </details>
  )
}

export function Cameras({ cameras, aiportEnabled, range, cameraCounts, incomplete, refreshProfiles }: {
  cameras: CameraView[]
  aiportEnabled: boolean
  range: HistoryRange | null
  incomplete: boolean
  cameraCounts: Record<string, number> | null
  refreshProfiles?: (deviceId: string) => Promise<void>
}) {
  const totals = cameraTotals(cameras)
  return (
    <section id="cameras" className="scroll-mt-28">
      <SectionHead
        title="Cameras"
        meta={cameras.length ? `${totals.streaming} of ${totals.count} streaming · ${totals.bytesLabel} relayed` : undefined}
      />
      {cameras.length === 0 ? (
        <Empty className="border bg-card">
          <EmptyHeader>
            <EmptyMedia variant="icon">
              <Cctv strokeWidth={1.75} />
            </EmptyMedia>
            <EmptyTitle>No paired cameras</EmptyTitle>
            <EmptyDescription>
              {aiportEnabled
                ? "Adopt the virtual AI Port in UniFi Protect and pair ONVIF cameras to it. They’ll show up here."
                : "The virtual AI Port is off. Set aiport.enabled: true to run smart detections on ONVIF cameras."}
            </EmptyDescription>
          </EmptyHeader>
        </Empty>
      ) : (
        <div className="overflow-hidden rounded-lg border bg-card">
          <Table>
            <TableHeader>
              <TableRow className="hover:bg-transparent">
                <TableHead className="h-10 pl-4 text-xs font-medium text-muted-foreground">Camera</TableHead>
                <TableHead className="hidden h-10 text-xs font-medium text-muted-foreground sm:table-cell">Stream</TableHead>
                <TableHead className="hidden h-10 text-xs font-medium text-muted-foreground lg:table-cell">Channels</TableHead>
                <TableHead className="h-10 text-xs font-medium text-muted-foreground">Detections</TableHead>
                <TableHead className="hidden h-10 text-right text-xs font-medium text-muted-foreground md:table-cell" title="Frames analyzed since Keystone started">Frames</TableHead>
                <TableHead className="h-10 pr-4 text-right text-xs font-medium text-muted-foreground"
                  title={range ? `AI Port events emitted · ${RANGES[range].label}` : "AI Port events emitted since startup"}>
                  Events <span className="font-normal">· {range ?? "session"}</span>
                </TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {cameras.map((cam) => (
                <TableRow key={cam.id || cam.name} className="h-14">
                  <TableCell className="max-w-56 pl-4">
                    <div className="flex items-center gap-2.5">
                      <Tooltip>
                        <TooltipTrigger asChild>
                          <span className="grid size-4 place-items-center">
                            <StatusDot tone={cam.state === "live" ? "ok" : cam.state === "partial" ? "warn" : "off"} />
                          </span>
                        </TooltipTrigger>
                        <TooltipContent>{STATE_COPY[cam.state]}</TooltipContent>
                      </Tooltip>
                      <div className="min-w-0">
                        <p className="truncate font-medium">{cam.name}</p>
                        {cam.showId && <p className="truncate font-mono text-[11px] text-muted-foreground">{cam.id}</p>}
                        {aiportEnabled && <ProfileDiscovery camera={cam} refresh={refreshProfiles} />}
                      </div>
                    </div>
                  </TableCell>
                  <TableCell className="hidden sm:table-cell">
                    <div className="flex items-center gap-2">
                      <span className="font-mono text-xs tabular">
                        {cam.resolution}
                        {cam.fps ? <span className="text-muted-foreground"> · {cam.fps} fps</span> : null}
                      </span>
                      {cam.hwaccelLabel && (
                        <SoftBadge tone="info" title={`Hardware video decode via ${cam.hwaccelLabel}`}>
                          {cam.hwaccelLabel}
                        </SoftBadge>
                      )}
                    </div>
                  </TableCell>
                  <TableCell className="hidden lg:table-cell">
                    <Channels cam={cam} />
                  </TableCell>
                  <TableCell>
                    <DetectionIcons cam={cam} />
                  </TableCell>
                  <TableCell className="hidden text-right font-mono text-xs tabular md:table-cell">
                    {fmtInt(cam.frames)}
                  </TableCell>
                  <TableCell className="pr-4 text-right font-mono text-xs tabular"
                    title={incomplete ? "Some events in this period could not be saved" : undefined}>
                    {incomplete && "≥"}
                    {range
                      ? cameraCounts ? fmtInt(cameraCounts[cam.id] ?? 0) : "—"
                      : fmtInt(cam.events + cam.audioEvents)}
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </div>
      )}
    </section>
  )
}
