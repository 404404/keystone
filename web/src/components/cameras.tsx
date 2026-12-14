import type { LucideIcon } from "lucide-react"
import { Fragment, useState } from "react"
import { AudioLines, Car, ChevronDown, Cctv, Package, PawPrint, RefreshCw, RectangleHorizontal, ScanFace, User } from "lucide-react"
import { cn } from "cn"

import { SectionHead } from "@/components/services"
import { SoftBadge, StatusDot } from "@/components/status"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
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
  if (video.displayAspectRatio) details.push(`DAR ${video.displayAspectRatio}`)
  if (video.sampleAspectRatio && video.sampleAspectRatio !== "1:1") details.push(`SAR ${video.sampleAspectRatio}`)
  if (typeof video.audio === "boolean") details.push(video.audio ? "audio" : "no audio")
  return details.filter(Boolean).join(" · ")
}

const DISCOVERY_LABEL: Record<NonNullable<OnvifProfileDiscovery["status"]>, string> = {
  not_requested: "Not refreshed",
  discovering: "Discovering profiles…",
  ready: "Discovery completed · playback checked",
  partial: "Discovery partial · some probes unavailable",
  no_verified_profiles: "No same-source profiles verified",
  unavailable: "Discovery unavailable",
}

function profileStatusLabel(status?: string) {
  switch (status) {
    case "source_matched": return "Source matched · view not proven"
    case "playable": return "Playable"
    case "not_observed": return "Not observed"
    case "incompatible": return "Incompatible"
    case "failed": return "Failed"
    default: return "Discovered"
  }
}

function profileEligibilityLabel(reason?: string | null) {
  switch (reason) {
    case "source_token_mismatch": return "The video source does not match the paired stream."
    case "source_view_mismatch": return "Crop or orientation differs from the paired view."
    case "source_view_unproven": return "The camera did not provide enough view configuration to verify this profile."
    case "display_aspect_mismatch": return "The displayed aspect ratio differs from the paired stream."
    case "display_aspect_unobserved": return "The media aspect ratio has not been observed yet."
    case "paired_profile_unavailable": return "The paired profile could not be identified."
    case "playback_not_verified": return "Playback has not been verified."
    case "not_observed": return "Playback was not observed in a completed probe."
    case "probe_timeout":
    case "timeout": return "FFprobe sampling timed out; packet and decode evidence is incomplete."
    case "no_media_packets": return "A completed sample contained no media packets."
    case "no_keyframe_observed": return "No keyframe was observed in the completed sample."
    case "no_decoded_frame": return "The sample contained no decodable video frame."
    case "decoded_frame_count_unavailable": return "The decoder frame count was unavailable."
    case "shared_relay_unavailable": return "Protect's shared relay was unavailable; this does not show that the paired stream is unplayable. Analyzer status is reported separately."
    case "shared_relay_codec_incompatible": return "Protect's shared relay could not carry this codec; the paired stream itself is not proven unplayable. Analyzer status is reported separately."
    case "shared_relay_not_observed": return "Protect's shared relay did not provide a complete probe sample; Analyzer status is reported separately."
    case "invalid_probe_output": return "FFprobe returned incomplete or invalid metadata."
    case "probe_failed": return "FFprobe could not complete the media probe."
    case "rtsp_redirect_rejected": return "The media source attempted a rejected RTSP redirect."
    case "failed": return "The stream probe failed."
    case "incompatible": return "The stream is incompatible with the analysis reader."
    default: return reason ? `Not selectable: ${reason.replaceAll("_", " ")}.` : null
  }
}

export type ProfileUpdate = {
  deviceId: string
  profileToken: string | null
  detectFps: number | null
  maxWidth: number | null
  snapshotMaxWidth?: number | null
  packageEnabled?: boolean | null
  lprProvider?: "native" | "disabled" | null
  name?: string | null
}

export type ProfileApplyResult = {
  active?: boolean
  mode?: string
  readerRestarted?: boolean
  status?: string
}

export function CameraAnalysisSettings({ camera, refresh, updateProfile, authenticated, globalDefaults }: {
  camera: CameraView
  refresh?: (deviceId: string) => Promise<void>
  updateProfile?: (request: ProfileUpdate) => Promise<ProfileApplyResult | void>
  authenticated: boolean
  globalDefaults?: { detectFps?: number; maxWidth?: number; snapshotMaxWidth?: number }
}) {
  const discovery = camera.profileDiscovery
  const analysis = camera.analysisStream
  const status = discovery?.status ?? "not_requested"
  const label = DISCOVERY_LABEL[status] ?? "Discovery unavailable"
  const currentSelection = analysis?.mode === "profile" ? analysis.selectedProfileToken ?? "" : ""
  const initial = {
    selection: currentSelection,
    detectFps: analysis?.configuredAnalysisFps == null ? "" : String(analysis.configuredAnalysisFps),
    maxWidth: analysis?.configuredAnalysisMaxWidth == null ? "" : String(analysis.configuredAnalysisMaxWidth),
    snapshotMaxWidth: analysis?.configuredSnapshotMaxWidth == null ? "" : String(analysis.configuredSnapshotMaxWidth),
    packageEnabled: analysis?.configuredPackageDetection == null
      ? "default"
      : analysis.configuredPackageDetection ? "enabled" : "disabled",
    lprProvider: analysis?.configuredLprProvider ?? "default",
    friendlyName: analysis?.friendlyNameOverride ?? "",
  }
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState("")
  const [success, setSuccess] = useState("")
  const [selection, setSelection] = useState(initial.selection)
  const [detectFps, setDetectFps] = useState(initial.detectFps)
  const [maxWidth, setMaxWidth] = useState(initial.maxWidth)
  const [snapshotMaxWidth, setSnapshotMaxWidth] = useState(initial.snapshotMaxWidth)
  const [packageEnabled, setPackageEnabled] = useState(initial.packageEnabled)
  const [lprProvider, setLprProvider] = useState(initial.lprProvider)
  const [friendlyName, setFriendlyName] = useState(initial.friendlyName)
  const [savedDraft, setSavedDraft] = useState(() => JSON.stringify(initial))
  const draftKey = JSON.stringify({ selection, detectFps, maxWidth, snapshotMaxWidth, packageEnabled, lprProvider, friendlyName })
  const dirty = draftKey !== savedDraft

  async function perform(action: () => Promise<void>) {
    if (busy) return
    setBusy(true)
    setError("")
    setSuccess("")
    try {
      await action()
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "The request failed.")
    } finally {
      setBusy(false)
    }
  }

  async function applySelection() {
    if (!updateProfile) return
    const request: ProfileUpdate = {
      deviceId: camera.id,
      profileToken: selection || null,
      detectFps: detectFps ? Number(detectFps) : null,
      maxWidth: maxWidth ? Number(maxWidth) : null,
      snapshotMaxWidth: snapshotMaxWidth ? Number(snapshotMaxWidth) : null,
      packageEnabled: packageEnabled === "default" ? null : packageEnabled === "enabled",
      lprProvider: lprProvider === "default" ? null : lprProvider as "native" | "disabled",
      name: friendlyName.trim() || null,
    }
    await perform(async () => {
      const result = await updateProfile(request)
      setSavedDraft(JSON.stringify({ selection, detectFps, maxWidth, snapshotMaxWidth, packageEnabled, lprProvider, friendlyName }))
      setSuccess(result?.readerRestarted
        ? result.active === false
          ? "Settings saved. The analyzer reader is still starting."
          : "Settings saved and the analyzer reader is active."
        : "Settings saved without restarting the analyzer reader.")
    })
  }

  return (
    <div className="space-y-4 text-xs">
      <div className="space-y-2 rounded-md border bg-muted/20 p-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <p className="font-medium">Protect stream and profile discovery</p>
            <p className="text-[11px] text-muted-foreground">Protect stream settings and the paired recording path are read only here.</p>
          </div>
        </div>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <span className="text-muted-foreground">{busy ? "Working…" : label}</span>
          <Button
            type="button"
            variant="outline"
            size="xs"
            disabled={!refresh || !authenticated || busy || discovery?.refreshInProgress}
            onClick={() => { if (refresh) void perform(() => refresh(camera.id)) }}
          >
            <RefreshCw className={cn("size-3", busy && "animate-spin")} />
            {discovery?.refreshInProgress ? "Refreshing…" : authenticated ? "Refresh profiles" : "Sign in to refresh"}
          </Button>
        </div>
        {discovery?.lastRefresh && (
          <p className="text-[11px] text-muted-foreground">
            Last successful refresh: {fmtShortDateTime(Date.parse(discovery.lastRefresh))}
          </p>
        )}
        <div className="grid gap-1 text-[10px] text-muted-foreground sm:grid-cols-2">
          <span>Last attempt: {discovery?.lastRefreshAttempt ? fmtShortDateTime(Date.parse(discovery.lastRefreshAttempt)) : "Not run"}</span>
          <span>Trigger: {discovery?.refreshTrigger ?? "Unknown"} · Status: {discovery?.status ?? "Unknown"}</span>
          <span>Next refresh: {discovery?.nextScheduledRefresh ? fmtShortDateTime(Date.parse(discovery.nextScheduledRefresh)) : "Not scheduled"}</span>
          <span>Metadata cache: {discovery?.cacheFresh == null ? "Unknown" : discovery.cacheFresh ? "Current" : "Stale"}</span>
          {!!discovery?.detectedChanges?.length && <span className="sm:col-span-2">Detected changes: {discovery.detectedChanges.join(", ")}</span>}
        </div>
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
              <p className="mt-1 text-[10px] text-muted-foreground">Measured over {discovery.observedPaired.sampleSeconds}s from the Protect shared reader.</p>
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
                  <p className="text-[10px] text-muted-foreground">
                    {profileStatusLabel(profile.status)}
                    {profile.active ? " · Active" : profile.selected ? " · Selected" : ""}
                  </p>
                  {profileEligibilityLabel(profile.eligibilityReason) && (
                    <p className="text-[10px] text-muted-foreground">{profileEligibilityLabel(profile.eligibilityReason)}</p>
                  )}
                  {profile.playback && (
                    <p className="text-[10px] text-muted-foreground">
                      {profile.playback.transport ?? "transport unknown"}
                      {profile.playback.transport === "tcp" && (
                        <> · RTSP {profile.playback.rtspNegotiated === true ? "negotiated" : profile.playback.rtspNegotiated === false ? "not negotiated" : "state unknown"}</>
                      )}
                      {profile.playback.mediaPackets == null
                        ? " · packet count unavailable"
                        : ` · ${profile.playback.mediaPackets}${profile.playback.probeComplete === false ? "+ partial" : ""} packets`}
                      {profile.playback.keyFrameObserved === true
                        ? " · keyframe observed"
                        : profile.playback.keyFrameObserved === false
                          ? " · no keyframe in sample"
                          : " · keyframe unknown"}
                      {profile.playback.decodedFrames == null
                        ? " · decode count unknown"
                        : ` · ${profile.playback.decodedFrames} decoded frames`}
                    </p>
                  )}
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
              ? "Sign in, then refresh the paired camera's ONVIF Media service."
              : "No same-source Profile is ready for analysis. Discovery does not imply that a stream is playable."}
          </p>
        )}
      </div>
      <div className="space-y-3 rounded-md border bg-background p-3">
          <p className="text-[10px] font-medium uppercase tracking-wide text-muted-foreground">Analysis Stream</p>
          <p>
            Configured: {analysis?.mode === "profile" ? `Profile ${analysis.selectedProfileToken ?? "—"}` : "Follow Protect"}
            {" · "}Active: {analysis?.activeAnalysisStream === "onvif_profile"
              ? `Profile ${analysis.activeProfileToken ?? "—"}`
              : analysis?.activeAnalysisStream === "protect_paired" ? "Protect paired stream" : "not verified"}
            {" · "}{analysis?.status ?? "unknown"}
          </p>
          {analysis?.statusReason && <p className="text-muted-foreground">Status reason: {analysis.statusReason.replaceAll("_", " ")}</p>}
          <p className="text-muted-foreground">
            Protect relay: {camera.channels.some((channel) => channel.connected) ? "streaming" : "idle"}
            {" · "}Analysis reader: {analysis?.readerRunning ? "running" : "stopped"}
            {analysis?.readerPid ? ` · PID ${analysis.readerPid}` : ""}
            {analysis?.readerInputMode ? ` · ${analysis.readerInputMode.replaceAll("_", " ")}` : ""}
            {analysis?.analysisGeneration != null ? ` · generation ${analysis.readerAnalysisGeneration ?? "—"}/${analysis.analysisGeneration}` : ""}
            {analysis?.readerLastFrameAgeSeconds != null ? ` · frame ${analysis.readerLastFrameAgeSeconds}s ago` : ""}
          </p>
          <p><span className="text-muted-foreground">Media observation:</span> {videoParameters(analysis?.observed)}{analysis?.observedSource ? ` · ${analysis.observedSource.replaceAll("_", " ")}` : ""}</p>
          <p>
            <span className="text-muted-foreground">Actual analysis frame:</span>{" "}
            {videoParameters(analysis?.analysisResolution)}
            {analysis?.analysisResolutionMeasuredAt && (
              <span className="text-muted-foreground"> · measured {fmtShortDateTime(Date.parse(analysis.analysisResolutionMeasuredAt))}</span>
            )}
          </p>
          <p className="text-muted-foreground">
            Analysis FPS {analysis?.analysisFpsObserved ?? "—"} observed · {analysis?.analysisFpsTarget ?? "—"} target
            {" · "}inference {analysis?.inferenceFpsObserved ?? "—"} FPS
            {" · "}max width {analysis?.analysisMaxWidth ?? "—"}
            {" · "}{analysis?.decoderBackend ?? "unknown"} decode · {analysis?.inferenceProvider ?? "unknown"} inference
            {" · "}model {analysis?.modelStatus?.state ?? (analysis?.modelReady ? "ready" : "unloaded")}
          </p>
          <p className="text-muted-foreground">
            YOLOX runs {analysis?.inferenceCount ?? 0} · failures {analysis?.inferenceFailures ?? 0}
            {" · "}P50/P95 {analysis?.inferenceP50Ms ?? "—"}/{analysis?.inferenceP95Ms ?? "—"} ms
            {" · "}Package runs {analysis?.packageInferenceCount ?? 0} · failures {analysis?.packageInferenceFailures ?? 0}
            {" · "}LPR runs {analysis?.lprInferenceCount ?? 0} · failures {analysis?.lprInferenceFailures ?? 0}
          </p>
          {analysis?.failure && <p className="text-destructive">Status reason: {analysis.failure}</p>}
          {analysis?.switchFailure && <p className="text-destructive">Last switch result: {analysis.switchFailure}</p>}
          <div className="grid gap-3 sm:grid-cols-2">
            <label className="space-y-1">
              <span className="text-muted-foreground">Analysis Profile</span>
              <select className="h-8 w-full rounded-lg border border-input bg-background px-2" value={selection} onChange={(event) => setSelection(event.target.value)} disabled={!authenticated || busy}>
                <option value="">Follow Protect paired stream</option>
                {currentSelection && !discovery?.profiles?.some((p) => p.token === currentSelection) && (
                  <option value={currentSelection} disabled>Saved selection · needs revalidation</option>
                )}
                {discovery?.profiles?.map((profile) => {
                  const selectable = profile.status === "playable" && profile.viewCompatible === true && profile.sourceMatched !== false
                  return (
                  <option key={profile.token} value={profile.token} disabled={!selectable}>
                    {profile.name} · {(profile.observed?.codec ?? profile.encoding ?? "?").toUpperCase()} {profile.observed?.width ?? profile.width}×{profile.observed?.height ?? profile.height}{selectable ? "" : ` · ${profile.eligibilityReason ?? "not selectable"}`}
                  </option>
                )})}
              </select>
              {discovery?.profiles?.filter((profile) => profile.eligibilityReason).map((profile) => (
                <p key={profile.token} className="text-[10px] text-muted-foreground">{profile.name}: {profileEligibilityLabel(profile.eligibilityReason)}</p>
              ))}
            </label>
            <div className="grid grid-cols-2 gap-2">
              <label className="space-y-1">
                <span className="text-muted-foreground">Target FPS · default {globalDefaults?.detectFps ?? "—"}</span>
                <Input type="number" min="0.1" max="30" step="0.1" value={detectFps} onChange={(event) => setDetectFps(event.target.value)} disabled={!authenticated || busy} />
              </label>
              <label className="space-y-1">
                <span className="text-muted-foreground">Analysis max width · default {globalDefaults?.maxWidth ?? "—"}</span>
                <Input type="number" min="320" max="7680" step="2" value={maxWidth} onChange={(event) => setMaxWidth(event.target.value)} disabled={!authenticated || busy} />
              </label>
              <label className="space-y-1">
                <span className="text-muted-foreground">Snapshot max width · default {globalDefaults?.snapshotMaxWidth ?? "—"}</span>
                <Input type="number" min="0" max="7680" step="2" value={snapshotMaxWidth} onChange={(event) => setSnapshotMaxWidth(event.target.value)} disabled={!authenticated || busy} />
                <p className="text-[10px] text-muted-foreground">0 disables the separate larger event-snapshot output; blank inherits the default.</p>
              </label>
              <label className="space-y-1">
                <span className="text-muted-foreground">Package detection</span>
                <select className="h-8 w-full rounded-lg border border-input bg-background px-2" value={packageEnabled} onChange={(event) => setPackageEnabled(event.target.value)} disabled={!authenticated || busy}>
                  <option value="default">Follow global default</option>
                  <option value="enabled" disabled={!camera.analysisStream?.effectivePackageDetection && analysis?.configuredPackageDetection == null}>Enable where Protect allows</option>
                  <option value="disabled">Disabled for this camera</option>
                </select>
                <p className="text-[10px] text-muted-foreground">Protect detection type and zone settings remain authoritative.</p>
              </label>
              <label className="space-y-1">
                <span className="text-muted-foreground">LPR provider</span>
                <select className="h-8 w-full rounded-lg border border-input bg-background px-2" value={lprProvider} onChange={(event) => setLprProvider(event.target.value)} disabled={!authenticated || busy}>
                  <option value="default">Follow global default</option>
                  <option value="native" disabled={analysis?.effectiveLprProvider === "unavailable"}>Native LPR</option>
                  <option value="disabled">Disabled</option>
                  <option value="camera_osd" disabled>Camera OSD OCR · experimental, unavailable</option>
                  <option value="external" disabled>External Event · reserved</option>
                </select>
              </label>
              <label className="space-y-1 sm:col-span-2">
                <span className="text-muted-foreground">Friendly name override</span>
                <Input maxLength={64} value={friendlyName} onChange={(event) => setFriendlyName(event.target.value)} disabled={!authenticated || busy} placeholder={camera.name} />
              </label>
            </div>
          </div>
          <Button type="button" variant="outline" size="sm" disabled={!authenticated || !updateProfile || busy || !dirty} onClick={() => void applySelection()}>
            {busy ? "Validating and activating…" : "Apply settings"}
          </Button>
          {success && <p role="status" className="text-emerald-700 dark:text-emerald-400">{success}</p>}
          <p className="text-[10px] text-muted-foreground">
            Analyzer restarts: {analysis?.readerRestarts ?? 0} · input relay restarts: {analysis?.analysisInputRelayRestarts ?? 0}
            {" · Protect relay restarts: "}{analysis?.protectRelayRestarts ?? 0}
            {" · failed switches: "}{analysis?.fallbackCount ?? 0}
            {" · input mismatch: "}{analysis?.streamMismatch == null ? "unknown" : analysis.streamMismatch ? "yes" : "no"}
          </p>
      </div>
    </div>
  )
}

export function Cameras({ cameras, aiportEnabled, range, cameraCounts, incomplete }: {
  cameras: CameraView[]
  aiportEnabled: boolean
  range: HistoryRange | null
  incomplete: boolean
  cameraCounts: Record<string, number> | null
}) {
  const totals = cameraTotals(cameras)
  const [expandedCamera, setExpandedCamera] = useState<string | null>(null)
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
                <Fragment key={cam.id || cam.name}>
                <TableRow className="h-14">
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
                        <button type="button" className="truncate text-left font-medium hover:underline" aria-expanded={expandedCamera === cam.id} onClick={() => setExpandedCamera(expandedCamera === cam.id ? null : cam.id)}>
                          <span className="inline-flex items-center gap-1"><ChevronDown className={cn("size-3 transition-transform", expandedCamera === cam.id && "rotate-180")} />{cam.name}</span>
                        </button>
                        {cam.showId && <p className="truncate font-mono text-[11px] text-muted-foreground">{cam.id}</p>}
                        {aiportEnabled && <p className="truncate text-[10px] text-muted-foreground">{cam.analysisStream?.mode === "profile" ? "Independent analysis profile" : "Follow Protect"} · {cam.analysisStream?.status ?? "unknown"}</p>}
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
                {expandedCamera === cam.id && (
                  <TableRow className="hover:bg-transparent">
                    <TableCell colSpan={6} className="bg-muted/20 px-4 py-3">
                      <div className="grid gap-2 text-xs sm:grid-cols-2 lg:grid-cols-4">
                        <div><p className="text-[10px] uppercase tracking-wide text-muted-foreground">Protect declared</p><p>{cam.resolution}{cam.fps ? ` · ${cam.fps} fps` : ""}</p></div>
                        <div><p className="text-[10px] uppercase tracking-wide text-muted-foreground">Active analysis input</p><p>{videoParameters(cam.analysisStream?.observed)}{cam.analysisStream?.observedSource ? ` · ${cam.analysisStream.observedSource.replaceAll("_", " ")}` : ""}</p></div>
                        <div><p className="text-[10px] uppercase tracking-wide text-muted-foreground">Analysis output</p><p>{videoParameters(cam.analysisStream?.analysisResolution)}</p></div>
                        <div><p className="text-[10px] uppercase tracking-wide text-muted-foreground">Reader health</p><p>{cam.analysisStream?.status ?? "Unknown"}{cam.analysisStream?.readerLastFrameAgeSeconds == null ? "" : ` · frame ${cam.analysisStream.readerLastFrameAgeSeconds}s ago`}</p></div>
                        <div><p className="text-[10px] uppercase tracking-wide text-muted-foreground">Analysis FPS</p><p>{cam.analysisStream?.analysisFpsObserved ?? "—"} observed · {cam.analysisStream?.analysisFpsTarget ?? "—"} target</p></div>
                        <div><p className="text-[10px] uppercase tracking-wide text-muted-foreground">Inference</p><p>{cam.analysisStream?.inferenceFpsObserved ?? "—"} FPS · {cam.analysisStream?.inferenceProvider ?? "Unknown"} · {cam.analysisStream?.modelStatus?.state ?? "Unknown"}</p></div>
                        <div><p className="text-[10px] uppercase tracking-wide text-muted-foreground">Reader restarts / failed switches</p><p>{cam.analysisStream?.readerRestarts ?? 0} / {cam.analysisStream?.fallbackCount ?? 0}</p></div>
                        {cam.analysisStream?.failure && <div className="text-destructive"><p className="text-[10px] uppercase tracking-wide">Failure</p><p>{cam.analysisStream.failure}</p></div>}
                      </div>
                    </TableCell>
                  </TableRow>
                )}
                </Fragment>
              ))}
            </TableBody>
          </Table>
        </div>
      )}
    </section>
  )
}
