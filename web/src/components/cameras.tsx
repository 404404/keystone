import type { LucideIcon } from "lucide-react"
import { Fragment, useEffect, useRef, useState } from "react"
import { AudioLines, Car, ChevronDown, Cctv, Package, PawPrint, RefreshCw, RectangleHorizontal, ScanFace, User } from "lucide-react"
import { cn } from "cn"

import { LivePreview } from "@/components/live-preview"
import { SectionHead } from "@/components/services"
import { SoftBadge, StatusDot } from "@/components/status"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Empty, EmptyDescription, EmptyHeader, EmptyMedia, EmptyTitle } from "@/components/ui/empty"
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table"
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip"
import type { HistoryRange } from "@/lib/activity-history"
import type { ProfileOperation } from "@/hooks/use-profile-operations"
import { RANGES } from "@/lib/activity-history"
import type { CameraView, DetectionKey } from "@/lib/derive"
import type { OnvifProfileDiscovery, OnvifVideoParameters } from "@/lib/types"
import { cameraTotals } from "@/lib/derive"
import { fmtBytes, fmtInt, fmtLatency, fmtShortDateTime } from "@/lib/format"
import { dashboardErrorText, safeDashboardErrorCode, useI18n, type Translate } from "@/lib/i18n"

const RECOVERY_LABELS = {
  not_requested: "Not requested",
  active: "Active",
  cpu_fallback: "CPU fallback",
  cpu_fallback_backoff: "CPU fallback backoff",
  cpu_fallback_pending: "CPU fallback pending",
  recovering: "Recovering",
} as const

const DETECTION_META: Record<DetectionKey, { icon: LucideIcon; label: string }> = {
  person: { icon: User, label: "Person" },
  vehicle: { icon: Car, label: "Vehicle" },
  animal: { icon: PawPrint, label: "Animal" },
  face: { icon: ScanFace, label: "Face" },
  licensePlate: { icon: RectangleHorizontal, label: "License plate" },
  package: { icon: Package, label: "Package" },
}

function DetectionIcons({ cam }: { cam: CameraView }) {
  const { t, locale } = useI18n()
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
                {count > 0 && <span className="font-mono text-[11px] tabular">{fmtInt(count, locale)}</span>}
              </span>
            </TooltipTrigger>
            <TooltipContent>
              {t(meta.label)}
              {count > 0 ? ` · ${fmtInt(count, locale)} ${t("detected")}` : ""}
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
          <TooltipContent>{t("Audio:")} {cam.audio.join(", ")}</TooltipContent>
        </Tooltip>
      )}
    </div>
  )
}

function Channels({ cam }: { cam: CameraView }) {
  const { t } = useI18n()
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
            {ch.connected ? t("Streaming") : t("Idle")} · {fmtBytes(ch.bytes)} {t("relayed")}
            <span className="block font-mono opacity-70">{ch.stream}</span>
          </TooltipContent>
        </Tooltip>
      ))}
    </div>
  )
}

const STATE_COPY = { live: "All channels streaming", partial: "Some channels idle", idle: "Not streaming" }

function videoParameters(video: OnvifVideoParameters | null | undefined, locale: string, t: Translate) {
  if (!video) return "Not observed"
  const resolution = video.width && video.height ? `${video.width}×${video.height}` : "—"
  const details: (string | null)[] = [(video.codec ?? video.encoding)?.toUpperCase() ?? null, resolution, video.fps ? `${video.fps} fps` : null]
  if (video.bitrateKbps) details.push(`${fmtInt(video.bitrateKbps, locale)} kb/s`)
  if (video.displayAspectRatio) details.push(`DAR ${video.displayAspectRatio}`)
  if (video.sampleAspectRatio && video.sampleAspectRatio !== "1:1") details.push(`SAR ${video.sampleAspectRatio}`)
  if (typeof video.audio === "boolean") details.push(t(video.audio ? "audio" : "no audio"))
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
    case "profile_catalog_stale": return "The profile catalog is stale. Refresh profiles before selecting."
    case "media_evidence_stale": return "Playback evidence is stale. Refresh profiles before selecting."
    case "view_compatibility_unproven": return "The camera view could not be verified against the paired stream."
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
  profileToken?: string | null
  detectFps?: number | null
  inferenceMode?: "adaptive" | "fixed" | null
  maxWidth?: number | null
  snapshotMaxWidth?: number | null
  packageEnabled?: boolean | null
  lprProvider?: "native" | "disabled" | null
  name?: string | null
  hdSnapshotsEnabled?: boolean | null
  protectOverlayEnabled?: boolean | null
  plateOsdEnabled?: boolean | null
}

const advancedFeatureKeys = ["hdSnapshotsEnabled", "protectOverlayEnabled", "plateOsdEnabled"] as const
type AdvancedFeatureKey = typeof advancedFeatureKeys[number]
type FeatureChoices = Record<AdvancedFeatureKey, "default" | "enabled" | "disabled">

export type ProfileApplyResult = {
  active?: boolean
  mode?: string
  readerRestarted?: boolean
  status?: string
  phase?: string
}

export function CameraAnalysisSettings({ camera, refresh, updateProfile, authenticated, globalDefaults, operation, retryOperation, dismissOperation }: {
  camera: CameraView
  refresh?: (deviceId: string) => Promise<void>
  updateProfile?: (request: ProfileUpdate) => Promise<ProfileApplyResult | void>
  authenticated: boolean
  operation?: ProfileOperation
  retryOperation: () => void
  dismissOperation: () => void
  globalDefaults?: { detectFps?: number; maxWidth?: number; snapshotMaxWidth?: number }
}) {
  const { t, locale } = useI18n()
  const discovery = camera.profileDiscovery
  const analysis = camera.analysisStream
  const status = discovery?.status ?? "not_requested"
  const label = t(DISCOVERY_LABEL[status] ?? "Discovery unavailable")
  const currentSelection = analysis?.mode === "profile" ? analysis.selectedProfileToken ?? "" : ""
  const pairedOptions = discovery?.profiles?.filter((profile) =>
    profile.matchesPairedStream && profile.status === "playable"
      && profile.viewCompatible === true && profile.sourceMatched && !profile.eligibilityReason
  ) ?? []
  const structuralMismatch = analysis?.streamStructuralMismatch ?? (
    analysis?.streamMismatchFields
      ? Object.entries(analysis.streamMismatchFields).some(([key, value]) => key !== "bitrateKbps" && value)
      : analysis?.streamMismatch
  )
  const bitrateAdvisory = analysis?.streamAdvisoryFields?.bitrateKbps
    ?? analysis?.streamMismatchFields?.bitrateKbps
  const initial = {
    selection: currentSelection,
    detectFps: analysis?.configuredAnalysisFps == null ? "" : String(analysis.configuredAnalysisFps),
    inferenceMode: (analysis?.configuredInferenceMode ?? "default") as "adaptive" | "fixed" | "default",
    maxWidth: analysis?.configuredAnalysisMaxWidth == null ? "" : String(analysis.configuredAnalysisMaxWidth),
    snapshotMaxWidth: analysis?.configuredSnapshotMaxWidth == null ? "" : String(analysis.configuredSnapshotMaxWidth),
    packageEnabled: analysis?.configuredPackageDetection == null
      ? "default"
      : analysis.configuredPackageDetection ? "enabled" : "disabled",
    lprProvider: analysis?.configuredLprProvider ?? "default",
    friendlyName: analysis?.friendlyNameOverride ?? "",
    features: Object.fromEntries(advancedFeatureKeys.map((key) => {
      const value = analysis?.configuredAdvancedFeatures?.[key]
      return [key, value == null ? "default" : value ? "enabled" : "disabled"]
    })) as FeatureChoices,
  }
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState("")
  const [success, setSuccess] = useState("")
  const [selection, setSelection] = useState(initial.selection)
  const [detectFps, setDetectFps] = useState(initial.detectFps)
  const [inferenceMode, setInferenceMode] = useState(initial.inferenceMode)
  const [maxWidth, setMaxWidth] = useState(initial.maxWidth)
  const [snapshotMaxWidth, setSnapshotMaxWidth] = useState(initial.snapshotMaxWidth)
  const [packageEnabled, setPackageEnabled] = useState(initial.packageEnabled)
  const [lprProvider, setLprProvider] = useState(initial.lprProvider)
  const [friendlyName, setFriendlyName] = useState(initial.friendlyName)
  const [features, setFeatures] = useState(initial.features)
  const [savedDraft, setSavedDraft] = useState(() => JSON.stringify(initial))
  const lastServerDraft = useRef(JSON.stringify(initial))
  const serverDraft = JSON.stringify(initial)
  const draftKey = JSON.stringify({ selection, detectFps, inferenceMode, maxWidth, snapshotMaxWidth, packageEnabled, lprProvider, friendlyName, features })
  const dirty = draftKey !== savedDraft
  const operationPending = operation?.status === "waiting" || operation?.status === "unconfirmed"
  const pairedHighResolution = analysis?.activeAnalysisStream === "protect_paired"
    && (analysis.observedSource === "active_rtsp_reader" || analysis.observedSource === "paired_stream_observation")
    && (analysis.observed?.width ?? 0) >= 1920 && (analysis.observed?.height ?? 0) >= 1080

  useEffect(() => {
    if (serverDraft === lastServerDraft.current) return
    lastServerDraft.current = serverDraft
    if (draftKey === savedDraft) {
      const next = JSON.parse(serverDraft) as typeof initial
      setSelection(next.selection)
      setDetectFps(next.detectFps)
      setInferenceMode(next.inferenceMode)
      setMaxWidth(next.maxWidth)
      setSnapshotMaxWidth(next.snapshotMaxWidth)
      setPackageEnabled(next.packageEnabled)
      setLprProvider(next.lprProvider)
      setFriendlyName(next.friendlyName)
      setFeatures(next.features)
    }
    setSavedDraft(serverDraft)
  }, [serverDraft, draftKey, savedDraft])

  async function perform(action: () => Promise<void>) {
    if (busy || operationPending) return
    setBusy(true)
    setError("")
    setSuccess("")
    try {
      await action()
    } catch (cause) {
      setError(safeDashboardErrorCode(cause instanceof Error ? cause.message : undefined))
    } finally {
      setBusy(false)
    }
  }

  async function applySelection() {
    if (!updateProfile) return
    const saved = JSON.parse(savedDraft) as typeof initial
    const request: ProfileUpdate = { deviceId: camera.id }
    if (selection !== saved.selection) request.profileToken = selection || null
    if (detectFps !== saved.detectFps) request.detectFps = detectFps ? Number(detectFps) : null
    if (inferenceMode !== saved.inferenceMode) request.inferenceMode = inferenceMode === "default" ? null : inferenceMode
    if (maxWidth !== saved.maxWidth) request.maxWidth = maxWidth ? Number(maxWidth) : null
    if (snapshotMaxWidth !== saved.snapshotMaxWidth) request.snapshotMaxWidth = snapshotMaxWidth ? Number(snapshotMaxWidth) : null
    if (packageEnabled !== saved.packageEnabled) request.packageEnabled = packageEnabled === "default" ? null : packageEnabled === "enabled"
    if (lprProvider !== saved.lprProvider) request.lprProvider = lprProvider === "default" ? null : lprProvider as "native" | "disabled"
    if (friendlyName !== saved.friendlyName) request.name = friendlyName.trim() || null
    for (const key of advancedFeatureKeys) {
      if (features[key] !== saved.features[key]) request[key] = features[key] === "default" ? null : features[key] === "enabled"
    }
    await perform(async () => {
      const result = await updateProfile(request)
      if (result?.status === "queued" || result?.status === "unconfirmed") return
      setSuccess(result?.readerRestarted
        ? result.active === false
          ? t("Settings saved. The analyzer reader is still starting.")
          : t("Settings saved and the analyzer reader is active.")
        : t("Settings saved without restarting the analyzer reader."))
    })
  }

  return (
    <div className="space-y-4 text-xs">
      <div className="space-y-2 rounded-md border bg-muted/20 p-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <p className="font-medium">{t("Protect stream and profile discovery")}</p>
            <p className="text-[11px] text-muted-foreground">{t("Protect stream settings and the paired recording path are read only here.")}</p>
          </div>
        </div>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <span className="text-muted-foreground">{busy ? t("Working…") : label}</span>
          <Button
            type="button"
            variant="outline"
            size="xs"
            disabled={!refresh || !authenticated || busy || discovery?.refreshInProgress}
            onClick={() => { if (refresh) void perform(() => refresh(camera.id)) }}
          >
            <RefreshCw className={cn("size-3", busy && "animate-spin")} />
            {discovery?.refreshInProgress ? t("Refreshing…") : authenticated ? t("Refresh profiles") : t("Sign in to refresh")}
          </Button>
        </div>
        {discovery?.lastRefresh && (
          <p className="text-[11px] text-muted-foreground">
            {t("Last successful refresh:")} {fmtShortDateTime(Date.parse(discovery.lastRefresh), locale)}
          </p>
        )}
        <div className="grid gap-1 text-[10px] text-muted-foreground sm:grid-cols-2">
          <span>{t("Last attempt:")} {discovery?.lastRefreshAttempt ? fmtShortDateTime(Date.parse(discovery.lastRefreshAttempt), locale) : t("Not run")}</span>
          <span>{t("Trigger:")} {t(discovery?.refreshTrigger ?? "Unknown")} · {t("Status:")} {t(discovery?.status ?? "Unknown")}</span>
          <span>{t("Next refresh:")} {discovery?.nextScheduledRefresh ? fmtShortDateTime(Date.parse(discovery.nextScheduledRefresh), locale) : t("Not scheduled")}</span>
          <span>{t("Metadata cache:")} {discovery?.cacheFresh == null ? t("Unknown") : discovery.cacheFresh ? t("Current") : t("Stale")}</span>
          {!!discovery?.detectedChanges?.length && <span className="sm:col-span-2">{t("Detected changes:")} {discovery.detectedChanges.map((change) => t(change)).join(", ")}</span>}
        </div>
        {error && <p role="alert" className="text-destructive">{dashboardErrorText(t, error)}</p>}
        <div className="grid gap-2 sm:grid-cols-2">
          <div className="rounded border bg-background p-2">
            <p className="mb-1 text-[10px] font-medium uppercase tracking-wide text-muted-foreground">{t("Protect declared stream")}</p>
            <p>{videoParameters(discovery?.protectDeclared, locale, t)}</p>
            {!discovery?.protectDeclared?.encoding && <p className="mt-1 text-[10px] text-muted-foreground">{t("Codec and bitrate were not supplied in the pairing message.")}</p>}
          </div>
          <div className="rounded border bg-background p-2">
            <p className="mb-1 text-[10px] font-medium uppercase tracking-wide text-muted-foreground">{t("Observed paired stream")}</p>
            <p>{videoParameters(discovery?.observedPaired, locale, t)}</p>
            {discovery?.observedPaired?.sampleSeconds && (
              <p className="mt-1 text-[10px] text-muted-foreground">{t("Measured over {seconds}s from the Protect shared reader.", { seconds: discovery.observedPaired.sampleSeconds })}</p>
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
                    {t(profileStatusLabel(profile.status))}
                    {profile.active ? ` · ${t("Active")}` : profile.selected ? ` · ${t("Selected")}` : ""}
                  </p>
                  {profileEligibilityLabel(profile.eligibilityReason) && (
                    <p className="text-[10px] text-muted-foreground">{t(profileEligibilityLabel(profile.eligibilityReason) ?? "")}</p>
                  )}
                  {profile.playback && (
                    <p className="text-[10px] text-muted-foreground">
                      {t(profile.playback.transport ?? "transport unknown")}
                      {profile.playback.transport === "tcp" && (
                        <> · RTSP {t(profile.playback.rtspNegotiated === true ? "negotiated" : profile.playback.rtspNegotiated === false ? "not negotiated" : "state unknown")}</>
                      )}
                      {profile.playback.mediaPackets == null
                        ? ` · ${t("packet count unavailable")}`
                        : ` · ${fmtInt(profile.playback.mediaPackets, locale)}${profile.playback.probeComplete === false ? ` ${t("partial")}` : ""} ${t("packets")}`}
                      {profile.playback.keyFrameObserved === true
                        ? ` · ${t("keyframe observed")}`
                        : profile.playback.keyFrameObserved === false
                          ? ` · ${t("no keyframe in sample")}`
                          : ` · ${t("keyframe unknown")}`}
                      {profile.playback.decodedFrames == null
                        ? ` · ${t("decode count unknown")}`
                        : ` · ${fmtInt(profile.playback.decodedFrames, locale)} ${t("decoded frames")}`}
                    </p>
                  )}
                </div>
                <div>
                  <p><span className="text-muted-foreground">{t("Declared:")}</span> {videoParameters({
                    codec: profile.encoding,
                    width: profile.width,
                    height: profile.height,
                    fps: profile.fps,
                    bitrateKbps: profile.bitrateKbps,
                    audio: profile.audio,
                  }, locale, t)}</p>
                  <p><span className="text-muted-foreground">{t("Observed:")}</span> {videoParameters(profile.observed, locale, t)}</p>
                  {profile.playback?.cachedEvidenceStale && (
                    <p className="text-amber-700 dark:text-amber-400">{t("Previous verified media")} · {profile.observed?.observedAt ? fmtShortDateTime(Date.parse(profile.observed.observedAt), locale) : "—"}</p>
                  )}
                </div>
              </div>
            ))}
          </div>
        ) : (
          <p className="text-muted-foreground">
            {status === "not_requested" || status === "discovering"
              ? t("Sign in, then refresh the paired camera's ONVIF Media service.")
              : t("No same-source Profile is ready for analysis. Discovery does not imply that a stream is playable.")}
          </p>
        )}
      </div>
      <div className="space-y-3 rounded-md border bg-background p-3">
          <p className="text-[10px] font-medium uppercase tracking-wide text-muted-foreground">{t("Analysis Stream")}</p>
          <p>
            {t("Configured:")} {analysis?.mode === "profile" ? `Profile ${analysis.selectedProfileToken ?? "—"}` : t("Follow Protect")}
            {" · "}{t("Active:")} {analysis?.activeAnalysisStream === "onvif_profile"
              ? `Profile ${analysis.activeProfileToken ?? "—"}`
              : analysis?.activeAnalysisStream === "protect_paired" ? t("Protect paired stream") : t("not verified")}
            {" · "}{t(analysis?.status ?? "unknown")}
          </p>
          {pairedHighResolution && <p className="text-amber-700 dark:text-amber-400">{t("The active paired stream may require higher decoding load.")}</p>}
          {analysis?.statusReason && <p className="text-muted-foreground">{t("Status reason:")} {t(analysis.statusReason.replaceAll("_", " "))}</p>}
          <p className="text-muted-foreground">
            {t("Protect relay:")} {camera.channels.some((channel) => channel.connected) ? t("streaming") : t("idle")}
            {" · "}{t("Analysis reader:")} {analysis?.readerRunning ? t("running") : t("stopped")}
            {analysis?.readerPid ? ` · PID ${analysis.readerPid}` : ""}
            {analysis?.readerInputMode ? ` · ${analysis.readerInputMode.replaceAll("_", " ")}` : ""}
            {analysis?.analysisGeneration != null ? ` · generation ${analysis.readerAnalysisGeneration ?? "—"}/${analysis.analysisGeneration}` : ""}
            {analysis?.readerLastFrameAgeSeconds != null ? ` · frame ${analysis.readerLastFrameAgeSeconds}s ago` : ""}
          </p>
          <p><span className="text-muted-foreground">{t("Last media observation:")}</span> {videoParameters(analysis?.observed, locale, t)}{analysis?.observedSource ? ` · ${t("source")}: ${t(analysis.observedSource.replaceAll("_", " "))}` : ""}</p>
          {analysis?.activeReaderObserved && (
            <p className="text-muted-foreground">
              {t("Active reader input")} · {videoParameters(analysis.activeReaderObserved, locale, t)}
              {analysis.activeReaderObserved.observedAt && ` · ${fmtShortDateTime(Date.parse(analysis.activeReaderObserved.observedAt), locale)}`}
            </p>
          )}
          {analysis?.probePlayback && (
            <p className={analysis.probeEvidenceStale ? "text-amber-700 dark:text-amber-400" : "text-muted-foreground"}>
              {t("Latest profile verification")}: {t(analysis.probePlayback.status ?? "unknown")}
              {analysis.probePlayback.reason && ` · ${t(profileEligibilityLabel(analysis.probePlayback.reason) ?? "unknown")}`}
              {analysis.probeEvidenceStale && ` · ${t("Previous verified media")}`}
            </p>
          )}
          <p>
            <span className="text-muted-foreground">{t("Actual analysis frame:")}</span>{" "}
            {videoParameters(analysis?.analysisResolution, locale, t)}
            {analysis?.analysisResolutionMeasuredAt && (
              <span className="text-muted-foreground"> · {t("measured")} {fmtShortDateTime(Date.parse(analysis.analysisResolutionMeasuredAt), locale)}</span>
            )}
          </p>
          <p className="text-muted-foreground">
            {t("Reader output FPS:")} {analysis?.analysisFpsObserved ?? "—"}
            {" · "}{t("Consumer completed FPS:")} {analysis?.analysisConsumerFpsObserved ?? "—"}
            {analysis?.analysisConsumerFpsWindowSampleCount != null && ` (${analysis.analysisConsumerFpsWindowSampleCount} ${t("samples over {seconds}s", { seconds: analysis.analysisConsumerFpsWindowSpanSeconds ?? "—" })})`}
            {" · "}{t("YOLOX inference FPS:")} {analysis?.inferenceFpsObserved ?? "—"}
            {" · "}{t("Target FPS:")} {analysis?.analysisFpsTarget ?? "—"}
            {analysis?.analysisSourceRateLimited && ` · ${t("Source rate limited")} (${analysis.sourceFpsNominal} FPS)`}
            {" · "}{t("Analysis max width:")} {analysis?.analysisMaxWidth ?? "—"}
            {" · "}{t(analysis?.decoderBackend ?? "unknown")} {t("decode")} · {analysis?.inferenceProvider ?? t("unknown")} {t("inference")}
            {" · "}{t("model")} {t(analysis?.modelStatus?.state ?? (analysis?.modelReady ? "ready" : "unloaded"))}
          </p>
          <p className="text-muted-foreground">
            {t("Frames:")} {analysis?.analysisFramesReceived ?? "—"} {t("received")} · {analysis?.analysisFramesCompleted ?? "—"} {t("completed")}
            {" · "}{analysis?.analysisFramesInFlight ?? "—"} {t("in flight")} · {analysis?.analysisQueueDepth ?? "—"} {t("queued")}
            {" · "}{analysis?.analysisFramesDropped ?? "—"} {t("dropped")}
            {analysis?.analysisFramesDroppedByReason && Object.keys(analysis.analysisFramesDroppedByReason).length > 0
              ? ` (${Object.entries(analysis.analysisFramesDroppedByReason).map(([reason, count]) => `${t(reason.replaceAll("_", " "))}: ${count}`).join(", ")})`
              : ""}
          </p>
          {analysis?.modelStatus?.acceleration && (
            <p className="text-muted-foreground">
              {t("Inference device")}: {analysis.modelStatus.acceleration.actualProvider}
              {" · "}{t("Requested")}: {analysis.modelStatus.acceleration.requestedProvider}
              {analysis.modelStatus.acceleration.precision && ` · ${analysis.modelStatus.acceleration.precision}`}
              {analysis.modelStatus.acceleration.fallbackReason && ` · ${t("Fallback")}: ${t(analysis.modelStatus.acceleration.fallbackReason)}`}
              {analysis.modelStatus.acceleration.recoveryState && (
                <> · {t("Recovery state")}: {t(RECOVERY_LABELS[analysis.modelStatus.acceleration.recoveryState])}</>
              )}
            </p>
          )}
          {analysis?.decoderAcceleration && (
            <p className="text-muted-foreground">
              {t("Decoder acceleration")}: {t(analysis.decoderAcceleration.status ?? "unknown")}
              {" · "}{t("Requested")}: {analysis.decoderAcceleration.requested}
            </p>
          )}
          <p className="text-muted-foreground">
            {t("Consumer processing P50/P95:")} {analysis?.analysisConsumerProcessingP50Ms ?? "—"}/{analysis?.analysisConsumerProcessingP95Ms ?? "—"} ms
            {" · "}{t("Queue wait P50/P95:")} {analysis?.analysisConsumerQueueWaitP50Ms ?? "—"}/{analysis?.analysisConsumerQueueWaitP95Ms ?? "—"} ms
            {analysis?.analysisConsumerProcessingLastMs != null && ` · ${t("Last frame processing:")} ${analysis.analysisConsumerProcessingLastMs} ms`}
          </p>
          <p className="text-muted-foreground">
            {t("Model calls:")} {t("attempts / successful / failed")} · YOLOX {fmtInt((analysis?.inferenceCount ?? 0) + (analysis?.inferenceFailures ?? 0), locale)}/{fmtInt(analysis?.inferenceCount ?? 0, locale)}/{fmtInt(analysis?.inferenceFailures ?? 0, locale)}
            {` · P50/P95 ${fmtLatency(analysis?.inferenceP50Ms, locale)}/${fmtLatency(analysis?.inferenceP95Ms, locale)}`}
            {" · "}{t("Package")} {fmtInt(analysis?.packageInferenceAttempts ?? 0, locale)}/{fmtInt(analysis?.packageInferenceCount ?? 0, locale)}/{fmtInt(analysis?.packageInferenceFailures ?? 0, locale)}
            {` · P50/P95 ${fmtLatency(analysis?.packageInferenceP50Ms, locale)}/${fmtLatency(analysis?.packageInferenceP95Ms, locale)}`}
            {" · "}{t("LPR")} {fmtInt((analysis?.lprInferenceCount ?? 0) + (analysis?.lprInferenceFailures ?? 0), locale)}/{fmtInt(analysis?.lprInferenceCount ?? 0, locale)}/{fmtInt(analysis?.lprInferenceFailures ?? 0, locale)}
            {` · P50/P95 ${fmtLatency(analysis?.lprInferenceP50Ms, locale)}/${fmtLatency(analysis?.lprInferenceP95Ms, locale)}`}
            {" · "}{t("OCR calls are not exposed by this API.")}
          </p>
          {analysis?.basicEventEvidence && (
            <div className="space-y-1 text-muted-foreground">
              <p>{t("Basic event evidence")}</p>
              {(["person", "vehicle", "animal"] as const).map((kind) => {
                const evidence = analysis.basicEventEvidence!
                return <p key={kind}>
                  {t(({ person: "Person", vehicle: "Vehicle", animal: "Animal" })[kind])}
                  {" · "}{t("Supported")}: {evidence.supported.includes(kind) ? t("yes") : t("no")}
                  {" · "}{t("Enabled")}: {evidence.enabled.includes(kind) ? t("yes") : t("no")}
                  {" · "}{t("Recognized")}: {fmtInt(evidence.recognized[kind] ?? 0, locale)}
                  {" · "}{t("Sent enter events")}: {fmtInt(evidence.sentEnter[kind] ?? 0, locale)}
                </p>
              })}
              <p>{t("Protect receipt and recording verification")}: {t("unknown")}</p>
            </div>
          )}
          {analysis?.smartDetectionDiagnostics && (
            <div className="space-y-1 text-muted-foreground">
              <p>{t("Smart detection coverage")}</p>
              {(["person", "vehicle", "animal"] as const).map((kind) => {
                const category = analysis.smartDetectionDiagnostics!.categories[kind]
                const coverage = {
                  all: "Full frame", partial: "Partial area", empty: "No effective area", unknown: "Unknown",
                }[category.coverage]
                return <p key={kind}>
                  {t(({ person: "Person", vehicle: "Vehicle", animal: "Animal" })[kind])}
                  {" · "}{t(coverage)}
                  {" · "}{t("Last recognized")}: {category.lastRecognizedAt ? new Date(category.lastRecognizedAt).toLocaleString(locale) : "—"}
                  {" · "}{t("Last sent enter")}: {category.lastSentEnterAt ? new Date(category.lastSentEnterAt).toLocaleString(locale) : "—"}
                </p>
              })}
              <p>{t("Last detection configuration change")}: {analysis.smartDetectionDiagnostics.lastConfigurationChangeAt
                ? new Date(analysis.smartDetectionDiagnostics.lastConfigurationChangeAt).toLocaleString(locale) : "—"}</p>
              {Object.values(analysis.smartDetectionDiagnostics.categories).some((category) => category.coverage === "empty") && (
                <p className="text-amber-600">{t("Some categories have no effective detection area.")}</p>
              )}
            </div>
          )}
          {analysis?.inferenceScheduler && (
            <div className="space-y-1 text-muted-foreground">
              <p>{t("Inference scheduler")} · {analysis.inferenceScheduler.active}/{analysis.inferenceScheduler.capacity}
                {" · "}{t("Waiting")}: {analysis.inferenceScheduler.waiting}</p>
              <p>{t("Queue wait P50/P95:")} {fmtLatency(analysis.inferenceScheduler.waitP50Ms, locale)}/{fmtLatency(analysis.inferenceScheduler.waitP95Ms, locale)}
                {" · "}{t("Model execution P50/P95")}: {fmtLatency(analysis.inferenceScheduler.executionP50Ms, locale)}/{fmtLatency(analysis.inferenceScheduler.executionP95Ms, locale)}</p>
            </div>
          )}
          {analysis?.failure && <p className="text-destructive">{t("Status reason:")} {dashboardErrorText(t, safeDashboardErrorCode(analysis.failure))}</p>}
          {analysis?.switchFailure && <p className="text-destructive">{t("Last switch result:")} {dashboardErrorText(t, safeDashboardErrorCode(analysis.switchFailure))}</p>}
          <div className="grid gap-3 sm:grid-cols-2">
            <label className="space-y-1">
              <span className="text-muted-foreground">{t("Analysis Profile")}</span>
              <select className="h-8 w-full rounded-lg border border-input bg-background px-2" value={selection} onChange={(event) => setSelection(event.target.value)} disabled={!authenticated || busy || operationPending}>
                <option value="">{t("Follow Protect paired stream")}</option>
                {currentSelection && !discovery?.profiles?.some((p) => p.token === currentSelection) && (
                  <option value={currentSelection} disabled>{t("Saved selection · needs revalidation")}</option>
                )}
                {discovery?.profiles?.map((profile) => {
                  const selectable = profile.status === "playable" && profile.viewCompatible === true
                    && profile.sourceMatched !== false && !profile.eligibilityReason
                  return (
                  <option key={profile.token} value={profile.token} disabled={!selectable}>
                    {profile.name} · {(profile.observed?.codec ?? profile.encoding ?? "?").toUpperCase()} {profile.observed?.width ?? profile.width}×{profile.observed?.height ?? profile.height}{selectable ? "" : ` · ${t(profileEligibilityLabel(profile.eligibilityReason) ?? "not selectable")}`}
                  </option>
                )})}
              </select>
              {pairedOptions.length === 1 && (
                <Button type="button" variant="outline" size="sm"
                  disabled={!authenticated || busy || operationPending || selection === pairedOptions[0].token}
                  onClick={() => setSelection(pairedOptions[0].token)}>
                  {t("Lock current paired stream for analysis")}
                </Button>
              )}
              {discovery?.profiles?.filter((profile) => profile.eligibilityReason).map((profile) => (
                <p key={profile.token} className="text-[10px] text-muted-foreground">{profile.name}: {t(profileEligibilityLabel(profile.eligibilityReason) ?? "")}</p>
              ))}
            </label>
            <div className="grid grid-cols-2 gap-2">
              <label className="space-y-1">
                <span className="text-muted-foreground">{t("Inference policy")} · {t(analysis?.effectiveInferenceMode ?? "unknown")}</span>
                <select className="h-8 w-full rounded-lg border border-input bg-background px-2"
                  value={inferenceMode} onChange={(event) => setInferenceMode(event.target.value as typeof inferenceMode)}
                  disabled={!authenticated || busy}>
                  <option value="default">{t("Follow global default")}</option>
                  <option value="adaptive">{t("Adaptive inference")}</option>
                  <option value="fixed">{t("Fixed-rate inference")}</option>
                </select>
              </label>
              <label className="space-y-1">
                <span className="text-muted-foreground">{t("Target FPS · default")} {globalDefaults?.detectFps ?? "—"}</span>
                <Input type="number" min="0.1" max="30" step="0.1" value={detectFps} onChange={(event) => setDetectFps(event.target.value)} disabled={!authenticated || busy} />
              </label>
              <label className="space-y-1">
                <span className="text-muted-foreground">{t("Analysis max width · default")} {globalDefaults?.maxWidth ?? "—"}</span>
                <Input type="number" min="320" max="7680" step="2" value={maxWidth} onChange={(event) => setMaxWidth(event.target.value)} disabled={!authenticated || busy} />
              </label>
              <label className="space-y-1">
                <span className="text-muted-foreground">{t("Snapshot max width · default")} {globalDefaults?.snapshotMaxWidth ?? "—"}</span>
                <Input type="number" min="0" max="7680" step="2" value={snapshotMaxWidth} onChange={(event) => setSnapshotMaxWidth(event.target.value)} disabled={!authenticated || busy} />
                <p className="text-[10px] text-muted-foreground">{t("0 disables the separate larger event-snapshot output; blank inherits the default.")}</p>
              </label>
              <label className="space-y-1">
                <span className="text-muted-foreground">{t("Package detection")}</span>
                <select className="h-8 w-full rounded-lg border border-input bg-background px-2" value={packageEnabled} onChange={(event) => setPackageEnabled(event.target.value)} disabled={!authenticated || busy}>
                  <option value="default">{t("Follow global default")}</option>
                  <option value="enabled" disabled={!camera.analysisStream?.effectivePackageDetection && analysis?.configuredPackageDetection == null}>{t("Enable where Protect allows")}</option>
                  <option value="disabled">{t("Disabled for this camera")}</option>
                </select>
                <p className="text-[10px] text-muted-foreground">{t("Protect detection type and zone settings remain authoritative.")}</p>
              </label>
              <label className="space-y-1">
                <span className="text-muted-foreground">{t("LPR provider")}</span>
                <select className="h-8 w-full rounded-lg border border-input bg-background px-2" value={lprProvider} onChange={(event) => setLprProvider(event.target.value)} disabled={!authenticated || busy}>
                  <option value="default">{t("Follow global default")}</option>
                  <option value="native" disabled={analysis?.effectiveLprProvider === "unavailable"}>{t("Native LPR")}</option>
                  <option value="disabled">{t("Disabled")}</option>
                  <option value="external" disabled>{t("External Event · reserved")}</option>
                </select>
                <p className="text-[10px] text-muted-foreground">{t("Camera OSD OCR is configured separately.")}</p>
              </label>
              <label className="space-y-1 sm:col-span-2">
                <span className="text-muted-foreground">{t("Friendly name override")}</span>
                <Input maxLength={64} value={friendlyName} onChange={(event) => setFriendlyName(event.target.value)} disabled={!authenticated || busy} placeholder={camera.name} />
                <p className="text-xs text-muted-foreground">{t("Name source")}: {t(analysis?.nameSource ?? "identifier")}</p>
              </label>
              {advancedFeatureKeys.map((key) => (
                <label key={key} className="space-y-1">
                  <span className="text-muted-foreground">{t(key === "hdSnapshotsEnabled" ? "HD snapshots" : key === "protectOverlayEnabled" ? "Protect overlay" : "Camera OSD OCR")}</span>
                  <select className="h-8 w-full rounded-lg border border-input bg-background px-2"
                    value={features[key]} disabled={!authenticated || busy}
                    onChange={(event) => setFeatures({ ...features, [key]: event.target.value as FeatureChoices[typeof key] })}>
                    <option value="default">{t("Follow global default")}</option>
                    <option value="enabled" disabled={key === "plateOsdEnabled" && !analysis?.plateOsd?.regions}>{t("Enabled")}</option>
                    <option value="disabled">{t("Disabled")}</option>
                  </select>
                  {key === "plateOsdEnabled" && <p className="text-[10px] text-muted-foreground">{t("Configure OSD regions in the configuration file first.")}</p>}
                </label>
              ))}
            </div>
          </div>
          <Button type="button" variant="outline" size="sm" disabled={!authenticated || !updateProfile || busy || operationPending || !dirty} onClick={() => void applySelection()}>
            {busy || operation?.status === "waiting" ? t(operation?.phase || "Validating and activating…") : t("Apply settings")}
          </Button>
          {operation?.status === "unconfirmed" && (
            <div role="status" className="space-y-2 text-muted-foreground">
              <p>{t("Operation status is unconfirmed. Check the current settings before retrying.")}</p>
              {operation.id && <Button type="button" variant="outline" size="sm" disabled={!authenticated} onClick={retryOperation}>{t("Check operation status")}</Button>}
              <Button type="button" variant="ghost" size="sm" onClick={dismissOperation}>{t("Dismiss status after checking")}</Button>
            </div>
          )}
          {operation?.status === "succeeded" && !dirty && <p role="status" className="text-emerald-700 dark:text-emerald-400">{t("Analysis settings updated.")}</p>}
          {operation?.status === "failed" && <p role="alert" className="text-destructive">{dashboardErrorText(t, safeDashboardErrorCode(operation.error))}</p>}
          {success && <p role="status" className="text-emerald-700 dark:text-emerald-400">{success}</p>}
          <p className="text-[10px] text-muted-foreground">
            {t("Analyzer restarts:")} {analysis?.readerRestarts ?? 0} · {t("input relay restarts:")} {analysis?.analysisInputRelayRestarts ?? 0}
            {" · "}{t("Protect relay restarts:")} {analysis?.protectRelayRestarts ?? 0}
            {" · "}{t("failed switches:")} {analysis?.fallbackCount ?? 0}
            {" · "}{t("Structural mismatch:")} {structuralMismatch == null
              ? t("unknown")
              : structuralMismatch ? t("yes") : t("no")}
            {bitrateAdvisory && ` · ${t("Bitrate differs (advisory)")}`}
          </p>
      </div>
    </div>
  )
}

export function Cameras({ cameras, aiportEnabled, authenticated, range, cameraCounts, incomplete }: {
  cameras: CameraView[]
  aiportEnabled: boolean
  authenticated: boolean
  range: HistoryRange | null
  incomplete: boolean
  cameraCounts: Record<string, number> | null
}) {
  const { t, locale } = useI18n()
  const totals = cameraTotals(cameras)
  const [expandedCamera, setExpandedCamera] = useState<string | null>(null)
  const [previewCamera, setPreviewCamera] = useState<string | null>(null)
  return (
    <section id="cameras" className="scroll-mt-28">
      <SectionHead
        title={t("Cameras")}
        meta={cameras.length ? t("{count} streaming · {bytes} relayed", { count: fmtInt(totals.streaming, locale), bytes: totals.bytesLabel }) : undefined}
      />
      {cameras.length === 0 ? (
        <Empty className="border bg-card">
          <EmptyHeader>
            <EmptyMedia variant="icon">
              <Cctv strokeWidth={1.75} />
            </EmptyMedia>
            <EmptyTitle>{t("No paired cameras")}</EmptyTitle>
            <EmptyDescription>
              {aiportEnabled
                ? t("Adopt the virtual AI Port in UniFi Protect and pair ONVIF cameras to it. They’ll show up here.")
                : t("The virtual AI Port is off. Set aiport.enabled: true to run smart detections on ONVIF cameras.")}
            </EmptyDescription>
          </EmptyHeader>
        </Empty>
      ) : (
        <div className="overflow-hidden rounded-lg border bg-card">
          <Table>
            <TableHeader>
              <TableRow className="hover:bg-transparent">
                <TableHead className="h-10 pl-4 text-xs font-medium text-muted-foreground">{t("Camera")}</TableHead>
                <TableHead className="hidden h-10 text-xs font-medium text-muted-foreground sm:table-cell">{t("Stream")}</TableHead>
                <TableHead className="hidden h-10 text-xs font-medium text-muted-foreground lg:table-cell">{t("Channels")}</TableHead>
                <TableHead className="h-10 text-xs font-medium text-muted-foreground">{t("Detections")}</TableHead>
                <TableHead className="hidden h-10 text-right text-xs font-medium text-muted-foreground md:table-cell" title={t("Frames analyzed since Keystone started")}>{t("Frames")}</TableHead>
                <TableHead className="h-10 pr-4 text-right text-xs font-medium text-muted-foreground"
                  title={range ? `${t("AI Port events emitted")} · ${t(RANGES[range].label)}` : t("AI Port events emitted since startup")}>
                  {t("Events")} <span className="font-normal">· {t(range ?? "session")}</span>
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
                        <TooltipContent>{t(STATE_COPY[cam.state])}</TooltipContent>
                      </Tooltip>
                      <div className="min-w-0">
                        <button type="button" className="truncate text-left font-medium hover:underline" aria-expanded={expandedCamera === cam.id} onClick={() => setExpandedCamera(expandedCamera === cam.id ? null : cam.id)}>
                          <span className="inline-flex items-center gap-1"><ChevronDown className={cn("size-3 transition-transform", expandedCamera === cam.id && "rotate-180")} />{cam.name}</span>
                        </button>
                        {cam.showId && <p className="truncate font-mono text-[11px] text-muted-foreground">{cam.id}</p>}
                        {aiportEnabled && <p className="truncate text-[10px] text-muted-foreground">{cam.analysisStream?.mode === "profile" ? t("Independent analysis profile") : t("Follow Protect")} · {t(cam.analysisStream?.status ?? "unknown")}</p>}
                        {cam.relayWarning && (
                          <SoftBadge tone="warn" className="mt-0.5" title={cam.relayWarning}>{t("H.264 required")}</SoftBadge>
                        )}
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
                        <SoftBadge tone="info" title={t("Hardware video decode via {backend}", { backend: cam.hwaccelLabel })}>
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
                    {fmtInt(cam.frames, locale)}
                  </TableCell>
                  <TableCell className="pr-4 text-right font-mono text-xs tabular"
                    title={incomplete ? t("Some events in this period could not be saved") : undefined}>
                    {incomplete && "≥"}
                    {range
                      ? cameraCounts ? fmtInt(cameraCounts[cam.id] ?? 0, locale) : "—"
                      : fmtInt(cam.events + cam.audioEvents, locale)}
                  </TableCell>
                </TableRow>
                {expandedCamera === cam.id && (
                  <TableRow className="hover:bg-transparent">
                    <TableCell colSpan={6} className="bg-muted/20 px-4 py-3">
                      {authenticated && <Button size="sm" variant="secondary" onClick={() => setPreviewCamera(previewCamera === cam.id ? null : cam.id)}>{t("Live preview")}</Button>}
                      {authenticated && previewCamera === cam.id && <LivePreview id={cam.id} name={cam.name} close={() => setPreviewCamera(null)} />}
                      <div className="grid gap-2 text-xs sm:grid-cols-2 lg:grid-cols-4">
                        <div><p className="text-[10px] uppercase tracking-wide text-muted-foreground">{t("Protect declared")}</p><p>{cam.resolution}{cam.fps ? ` · ${cam.fps} fps` : ""}</p></div>
                        <div><p className="text-[10px] uppercase tracking-wide text-muted-foreground">{t("Last media observation")}</p><p>{videoParameters(cam.analysisStream?.observed, locale, t)}{cam.analysisStream?.observedSource ? ` · ${t(cam.analysisStream.observedSource.replaceAll("_", " "))}` : ""}</p></div>
                        <div><p className="text-[10px] uppercase tracking-wide text-muted-foreground">{t("Analysis output")}</p><p>{videoParameters(cam.analysisStream?.analysisResolution, locale, t)}</p></div>
                        <div><p className="text-[10px] uppercase tracking-wide text-muted-foreground">{t("Reader health")}</p><p>{t(cam.analysisStream?.status ?? "Unknown")}{cam.analysisStream?.readerLastFrameAgeSeconds == null ? "" : ` · ${t("frame {seconds}s ago", { seconds: cam.analysisStream.readerLastFrameAgeSeconds })}`}</p></div>
                        <div><p className="text-[10px] uppercase tracking-wide text-muted-foreground">{t("Reader output FPS")}</p><p>{cam.analysisStream?.analysisFpsObserved ?? "—"} · {t("target")} {cam.analysisStream?.analysisFpsTarget ?? "—"}</p></div>
                        <div><p className="text-[10px] uppercase tracking-wide text-muted-foreground">{t("Consumer completed FPS")}</p><p>{cam.analysisStream?.analysisConsumerFpsObserved ?? "—"} · {cam.analysisStream?.analysisConsumerFpsWindowSampleCount ?? "—"} {t("samples in window")}</p></div>
                        <div><p className="text-[10px] uppercase tracking-wide text-muted-foreground">{t("YOLOX inference FPS")}</p><p>{cam.analysisStream?.inferenceFpsObserved ?? "—"} · {cam.analysisStream?.inferenceProvider ?? t("Unknown")} · {t(cam.analysisStream?.modelStatus?.state ?? "Unknown")}</p></div>
                        <div><p className="text-[10px] uppercase tracking-wide text-muted-foreground">{t("Reader restarts / failed switches")}</p><p>{cam.analysisStream?.readerRestarts ?? 0} / {cam.analysisStream?.fallbackCount ?? 0}</p></div>
                        <div><p className="text-[10px] uppercase tracking-wide text-muted-foreground">{t("Live preview")}</p><p>{t("Viewers")}: {cam.livePreview?.viewers ?? 0} · {cam.livePreview?.actualFps ?? "—"} FPS</p><p>{t(cam.livePreview?.available ? "Available" : "Unavailable")} · {t(cam.livePreview?.decoderRunning ? "Running" : "Stopped")}</p>{cam.livePreview?.resourcesReleased && <p>{t("Resources released")}</p>}{cam.livePreview?.lastError && <p>{t("Last error")}: {t(({ decoder_timeout: "Decoder timed out", decoder_failed: "Decoder failed", decoder_eof: "Decoder ended", decoder_buffer_limit: "Decoder buffer limit reached" } as Record<string, string>)[cam.livePreview.lastError] ?? cam.livePreview.lastError)}</p>}</div>
                        <div><p className="text-[10px] uppercase tracking-wide text-muted-foreground">{t("HD snapshots")}</p><p>{t("Matched / requested")}: {cam.hdSnapshots?.matched_requests ?? 0} / {cam.hdSnapshots?.requests ?? 0} · {cam.hdSnapshots?.matchRate ?? 0}%</p><p>{t("Fallback")}: {cam.hdSnapshots?.fallback ?? 0}</p><p>{t("Last decode / match error (ms)")}: {cam.hdSnapshots?.last_decode_ms ?? "—"} / {cam.hdSnapshots?.last_estimated_error_ms ?? "—"}</p><p>{t("Cache bytes")}: {cam.hdSnapshots?.cacheBytes ?? 0} · {t("Background tasks")}: {cam.hdSnapshots?.backgroundTasks ?? 0}</p></div>
                        <div><p className="text-[10px] uppercase tracking-wide text-muted-foreground">{t("Protect overlay")}</p><p>{t(cam.protectOverlay?.running ? "Running" : cam.protectOverlay?.enabled ? "Enabled" : "Disabled")}{cam.protectOverlay?.width ? ` · ${cam.protectOverlay.width}×${cam.protectOverlay.height} · ${cam.protectOverlay.fps} FPS` : ""}</p><p>{cam.protectOverlay?.encoder ?? "—"} · {t("Overlay restarts")}: {cam.protectOverlay?.restarts ?? 0}</p>{cam.protectOverlay?.fallbackReason && <p>{t("Fallback")}: {t(cam.protectOverlay.fallbackReason === "source_unavailable" ? "Source unavailable" : "Overlay unavailable")}</p>}</div>
                        <div><p className="text-[10px] uppercase tracking-wide text-muted-foreground">{t("Camera OSD OCR")}</p><p>{t(cam.analysisStream?.plateOsd?.enabled ? "Enabled" : "Disabled")} · {cam.analysisStream?.plateOsd?.provider ?? "—"} · {t("Regions")}: {cam.analysisStream?.plateOsd?.regions ?? 0}</p><p>{t("Language packs")}: {t(cam.analysisStream?.plateOsd?.languagesAvailable == null ? "Unknown" : cam.analysisStream.plateOsd.languagesAvailable ? "Available" : "Unavailable")}</p><p>{t("attempts / successful / failed")}: {cam.analysisStream?.plateOsd?.stats?.attempts ?? 0} / {cam.analysisStream?.plateOsd?.stats?.success ?? 0} / {cam.analysisStream?.plateOsd?.stats?.failed ?? 0}</p><p>{t("Confirmed / timeouts / cancelled")}: {cam.analysisStream?.plateOsd?.stats?.confirmed ?? 0} / {cam.analysisStream?.plateOsd?.stats?.timeout ?? 0} / {cam.analysisStream?.plateOsd?.stats?.cancelled ?? 0}</p><p>P50 / P95 / P99: {cam.analysisStream?.plateOsd?.p50Ms ?? "—"} / {cam.analysisStream?.plateOsd?.p95Ms ?? "—"} / {cam.analysisStream?.plateOsd?.p99Ms ?? "—"} ms</p></div>
                        {cam.analysisStream?.failure && <div className="text-destructive"><p className="text-[10px] uppercase tracking-wide">{t("Failure:")}</p><p>{t(cam.analysisStream.failure)}</p></div>}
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
