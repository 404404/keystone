import { useEffect, useRef, useState, type FormEvent } from "react"
import { Activity, Camera, Cpu, Settings2, ShieldCheck, SlidersHorizontal } from "lucide-react"

import { CameraAnalysisSettings, type ProfileApplyResult, type ProfileUpdate } from "@/components/cameras"
import { SectionHead } from "@/components/services"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet"
import type { CameraView } from "@/lib/derive"
import type { AiPortStatus, KeystoneStatus } from "@/lib/types"

type SettingsTab = "cameras" | "defaults" | "runtime" | "diagnostics"
type DefaultsUpdate = {
  detectFps: number | null
  maxWidth: number | null
  snapshotMaxWidth: number | null
  packageEnabled: boolean | null
  lprProvider: "native" | "disabled" | null
  refreshProfilesOnStartup: boolean
  automaticProfileRefresh: boolean
  profileRefreshIntervalSeconds: number
  profileVerificationTimeoutSeconds: number
  analysisActivationTimeoutSeconds: number
  revalidateChangedProfiles: boolean
}
type DefaultsApplyResult = { restartedCameras?: string[] }

const TABS: { id: SettingsTab; label: string; icon: typeof Camera }[] = [
  { id: "cameras", label: "Camera Settings", icon: Camera },
  { id: "defaults", label: "Global Defaults", icon: SlidersHorizontal },
  { id: "runtime", label: "Models / Runtime", icon: Cpu },
  { id: "diagnostics", label: "Diagnostics", icon: Activity },
]

function Stat({ label, value }: { label: string; value: string | number }) {
  return (
    <div className="min-w-0 rounded-md border bg-background px-3 py-2">
      <dt className="text-[10px] uppercase tracking-wide text-muted-foreground">{label}</dt>
      <dd className="mt-1 truncate font-mono text-sm tabular">{value}</dd>
    </div>
  )
}

function GlobalDefaults({ aiport, authenticated, onSave }: {
  aiport: AiPortStatus | undefined
  authenticated: boolean
  onSave: (value: DefaultsUpdate) => Promise<DefaultsApplyResult | void>
}) {
  const defaults = aiport?.analysisDefaults
  const effective = defaults?.effective
  const initialized = useRef(false)
  const [fps, setFps] = useState("")
  const [width, setWidth] = useState("")
  const [snapshotWidth, setSnapshotWidth] = useState("")
  const [packages, setPackages] = useState("default")
  const [lpr, setLpr] = useState("default")
  const [refreshOnStartup, setRefreshOnStartup] = useState(true)
  const [automaticRefresh, setAutomaticRefresh] = useState(true)
  const [refreshInterval, setRefreshInterval] = useState("900")
  const [verificationTimeout, setVerificationTimeout] = useState("60")
  const [activationTimeout, setActivationTimeout] = useState("60")
  const [revalidateChanged, setRevalidateChanged] = useState(true)
  const [saved, setSaved] = useState("")
  const [success, setSuccess] = useState("")
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState("")
  const draft = { fps, width, snapshotWidth, packages, lpr, refreshOnStartup, automaticRefresh, refreshInterval, verificationTimeout, activationTimeout, revalidateChanged }
  const draftKey = JSON.stringify(draft)
  const dirty = draftKey !== saved

  useEffect(() => {
    if (initialized.current || !effective) return
    initialized.current = true
    const initial = {
      fps: defaults?.configured?.detectFps == null ? "" : String(defaults.configured.detectFps),
      width: defaults?.configured?.maxWidth == null ? "" : String(defaults.configured.maxWidth),
      snapshotWidth: defaults?.configured?.snapshotMaxWidth == null ? "" : String(defaults.configured.snapshotMaxWidth),
      packages: defaults?.configured?.packageEnabled == null
        ? "default"
        : defaults.configured.packageEnabled ? "enabled" : "disabled",
      lpr: defaults?.configured?.lprProvider ?? "default",
      refreshOnStartup: aiport?.profileRefreshSettings?.refreshProfilesOnStartup ?? true,
      automaticRefresh: aiport?.profileRefreshSettings?.automaticProfileRefresh ?? true,
      refreshInterval: String(aiport?.profileRefreshSettings?.profileRefreshIntervalSeconds ?? 900),
      verificationTimeout: String(aiport?.profileRefreshSettings?.profileVerificationTimeoutSeconds ?? 60),
      activationTimeout: String(aiport?.profileRefreshSettings?.analysisActivationTimeoutSeconds ?? 60),
      revalidateChanged: aiport?.profileRefreshSettings?.revalidateChangedProfiles ?? true,
    }
    setFps(initial.fps)
    setWidth(initial.width)
    setSnapshotWidth(initial.snapshotWidth)
    setPackages(initial.packages)
    setLpr(initial.lpr)
    setRefreshOnStartup(initial.refreshOnStartup)
    setAutomaticRefresh(initial.automaticRefresh)
    setRefreshInterval(initial.refreshInterval)
    setVerificationTimeout(initial.verificationTimeout)
    setActivationTimeout(initial.activationTimeout)
    setRevalidateChanged(initial.revalidateChanged)
    setSaved(JSON.stringify(initial))
  }, [defaults, effective])

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!authenticated || busy || !dirty) return
    setBusy(true)
    setError("")
    setSuccess("")
    try {
      const value: DefaultsUpdate = {
        detectFps: fps ? Number(fps) : null,
        maxWidth: width ? Number(width) : null,
        snapshotMaxWidth: snapshotWidth ? Number(snapshotWidth) : snapshotWidth === "0" ? 0 : null,
        packageEnabled: packages === "default" ? null : packages === "enabled",
        lprProvider: lpr === "default" ? null : lpr as "native" | "disabled",
        refreshProfilesOnStartup: refreshOnStartup,
        automaticProfileRefresh: automaticRefresh,
        profileRefreshIntervalSeconds: Number(refreshInterval),
        profileVerificationTimeoutSeconds: Number(verificationTimeout),
        analysisActivationTimeoutSeconds: Number(activationTimeout),
        revalidateChangedProfiles: revalidateChanged,
      }
      const result = await onSave(value)
      setSaved(draftKey)
      const restarted = result?.restartedCameras?.length ?? 0
      setSuccess(restarted
        ? `Defaults saved. Analyzer readers restarted for ${restarted} camera${restarted === 1 ? "" : "s"}.`
        : "Defaults saved. No analyzer reader restart was needed.")
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Global defaults could not be saved.")
    } finally {
      setBusy(false)
    }
  }

  return (
    <form onSubmit={(event) => void submit(event)} className="space-y-4 rounded-lg border bg-card p-4">
      <div>
        <h3 className="text-sm font-semibold">Global analysis defaults</h3>
        <p className="mt-1 text-xs text-muted-foreground">Blank numeric fields inherit Keystone configuration. Camera overrides remain in effect.</p>
      </div>
      <dl className="grid gap-2 sm:grid-cols-2 lg:grid-cols-5">
        <Stat label="Effective analysis FPS" value={effective?.detectFps ?? "Unknown"} />
        <Stat label="Effective analysis width" value={effective?.maxWidth ?? "Unknown"} />
        <Stat label="Effective snapshot width" value={effective?.snapshotMaxWidth ?? "Unknown"} />
        <Stat label="Package default" value={effective?.packageEnabled == null ? "Unknown" : effective.packageEnabled ? "Enabled" : "Disabled"} />
        <Stat label="LPR default" value={effective?.lprProvider ?? "Unknown"} />
      </dl>
      <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
        <label className="space-y-1 text-xs">
          <span>Analysis FPS</span>
          <Input type="number" min="0.1" max="30" step="0.1" value={fps} onChange={(event) => setFps(event.target.value)} disabled={!authenticated || busy} placeholder={`Use ${effective?.detectFps ?? "config default"}`} />
        </label>
        <label className="space-y-1 text-xs">
          <span>Analysis max width</span>
          <Input type="number" min="320" max="7680" step="2" value={width} onChange={(event) => setWidth(event.target.value)} disabled={!authenticated || busy} placeholder={`Use ${effective?.maxWidth ?? "config default"}`} />
        </label>
        <label className="space-y-1 text-xs">
          <span>Snapshot max width</span>
          <Input type="number" min="0" max="7680" step="2" value={snapshotWidth} onChange={(event) => setSnapshotWidth(event.target.value)} disabled={!authenticated || busy} placeholder={`Use ${effective?.snapshotMaxWidth ?? "config default"}`} />
        </label>
        <label className="space-y-1 text-xs">
          <span>Package detection default</span>
          <select className="h-9 w-full rounded-lg border border-input bg-background px-2" value={packages} onChange={(event) => setPackages(event.target.value)} disabled={!authenticated || busy}>
            <option value="default">Use Keystone config</option>
            <option value="enabled" disabled={!aiport?.packageDetection?.enabled}>Enabled where Protect allows</option>
            <option value="disabled">Disabled</option>
          </select>
        </label>
        <label className="space-y-1 text-xs">
          <span>LPR provider default</span>
          <select className="h-9 w-full rounded-lg border border-input bg-background px-2" value={lpr} onChange={(event) => setLpr(event.target.value)} disabled={!authenticated || busy}>
            <option value="default">Use Keystone config</option>
            <option value="native" disabled={!aiport?.licensePlateRecognition}>Native LPR</option>
            <option value="disabled">Disabled</option>
            <option value="camera_osd" disabled>Camera OSD OCR · experimental, unavailable</option>
            <option value="external" disabled>External Event · reserved</option>
          </select>
        </label>
      </div>
      <div className="space-y-3 border-t pt-4">
        <div>
          <h4 className="text-sm font-semibold">ONVIF profile refresh</h4>
          <p className="mt-1 text-xs text-muted-foreground">Periodic refresh compares metadata first; new or changed profiles receive bounded TCP playback verification.</p>
        </div>
        <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
          <label className="flex items-center gap-2 text-xs"><input type="checkbox" checked={refreshOnStartup} onChange={(event) => setRefreshOnStartup(event.target.checked)} disabled={!authenticated || busy} /> Refresh profiles after pairing/startup</label>
          <label className="flex items-center gap-2 text-xs"><input type="checkbox" checked={automaticRefresh} onChange={(event) => setAutomaticRefresh(event.target.checked)} disabled={!authenticated || busy} /> Automatic profile refresh</label>
          <label className="flex items-center gap-2 text-xs"><input type="checkbox" checked={revalidateChanged} onChange={(event) => setRevalidateChanged(event.target.checked)} disabled={!authenticated || busy} /> Revalidate changed profiles</label>
          <label className="space-y-1 text-xs"><span>Refresh interval (seconds)</span><Input type="number" min="60" max="86400" step="60" value={refreshInterval} onChange={(event) => setRefreshInterval(event.target.value)} disabled={!authenticated || busy} /></label>
          <label className="space-y-1 text-xs"><span>Profile verification timeout (seconds, max 60)</span><Input type="number" min="5" max="60" step="1" value={verificationTimeout} onChange={(event) => setVerificationTimeout(event.target.value)} disabled={!authenticated || busy} /></label>
          <label className="space-y-1 text-xs"><span>Analyzer activation timeout (seconds, max 60)</span><Input type="number" min="5" max="60" step="1" value={activationTimeout} onChange={(event) => setActivationTimeout(event.target.value)} disabled={!authenticated || busy} /></label>
        </div>
      </div>
      {!authenticated && <p className="text-xs text-muted-foreground">Sign in to edit settings. Runtime status stays read only.</p>}
      {error && <p role="alert" className="text-xs text-destructive">{error}</p>}
      {success && <p role="status" className="text-xs text-emerald-700 dark:text-emerald-400">{success}</p>}
      <Button type="submit" size="sm" disabled={!authenticated || busy || !dirty}>{busy ? "Applying…" : "Apply defaults"}</Button>
    </form>
  )
}

function ModelsRuntime({ status }: { status: KeystoneStatus }) {
  const ap = status.aiport
  const detector = ap?.objectDetector
  const packageModel = ap?.packageDetector ?? ap?.packageDetection
  const lpr = status.lpr
  return (
    <div className="grid gap-3 lg:grid-cols-2">
      <article className="space-y-3 rounded-lg border bg-card p-4">
        <h3 className="flex items-center gap-2 text-sm font-semibold"><Cpu className="size-4" /> Object detector</h3>
        <dl className="grid grid-cols-2 gap-2">
          <Stat label="State" value={detector?.state ?? "Unknown"} />
          <Stat label="Provider" value={detector?.provider ?? ap?.detectorProvider ?? "Unknown"} />
          <Stat label="Inference runs" value={detector?.inferenceCount ?? "Unknown"} />
          <Stat label="Failures" value={detector?.inferenceFailures ?? "Unknown"} />
          <Stat label="Last inference" value={detector?.lastInferMs == null ? "Unknown" : `${detector.lastInferMs} ms`} />
          <Stat label="Ready" value={detector?.ready == null ? "Unknown" : detector.ready ? "Yes" : "No"} />
        </dl>
      </article>
      <article className="space-y-3 rounded-lg border bg-card p-4">
        <h3 className="flex items-center gap-2 text-sm font-semibold"><Settings2 className="size-4" /> Package detector</h3>
        <dl className="grid grid-cols-2 gap-2">
          <Stat label="Feature enabled" value={packageModel?.enabled == null ? "Unknown" : packageModel.enabled ? "Yes" : "No"} />
          <Stat label="Model state" value={String(packageModel?.state ?? (packageModel?.ready == null ? "Unknown" : packageModel.ready ? "Ready" : "Not ready"))} />
          <Stat label="Provider" value={String(packageModel?.provider ?? (packageModel?.state === "unloaded" ? "Not loaded" : "Unknown"))} />
          <Stat label="Successful scans since start" value={packageModel?.scansRun ?? "Unknown"} />
          <Stat label="Configured scan interval" value={packageModel?.scanIntervalSeconds == null ? "Unknown" : `${packageModel.scanIntervalSeconds}s`} />
        </dl>
        <p className="text-xs text-muted-foreground">D-FINE stays lazy loaded and runs only when package detection is enabled by Protect and due for a scan.</p>
      </article>
      <article className="space-y-3 rounded-lg border bg-card p-4">
        <h3 className="flex items-center gap-2 text-sm font-semibold"><ShieldCheck className="size-4" /> LPR and OSD OCR</h3>
        <dl className="grid grid-cols-2 gap-2">
          <Stat label="Native LPR" value={ap?.licensePlateRecognition == null ? "Unknown" : ap.licensePlateRecognition ? "Advertised" : "Unavailable"} />
          <Stat label="LPR model state" value={lpr?.state ?? (lpr?.ready == null ? "Unknown" : lpr.ready ? "Ready" : "Not ready")} />
          <Stat label="Plate detector" value={lpr?.detector ?? "Unknown"} />
          <Stat label="OCR model" value={lpr?.ocr ?? "Unknown"} />
          <Stat label="Detector provider" value={lpr?.detectorProvider ?? "Unknown"} />
          <Stat label="OCR provider" value={lpr?.ocrProvider ?? "Unknown"} />
          <Stat label="Frames scanned" value={lpr?.framesScanned ?? "Unknown"} />
          <Stat label="Last inference" value={lpr?.lastInferMs == null ? "Unknown" : `${lpr.lastInferMs} ms`} />
          <Stat label="Plates recognized" value={lpr?.platesRecognized ?? "Unknown"} />
        </dl>
        <p className="text-xs text-muted-foreground">Camera OSD OCR remains unavailable and disabled. The bundled CCT alphabet lacks Chinese provincial prefix characters, so it is not suitable for Chinese plate OCR.</p>
      </article>
      <article className="space-y-3 rounded-lg border bg-card p-4">
        <h3 className="flex items-center gap-2 text-sm font-semibold"><Cpu className="size-4" /> Decoder and inference runtime</h3>
        <dl className="grid grid-cols-2 gap-2">
          <Stat label="Hardware acceleration" value={status.acceleration?.label ?? "Unknown"} />
          <Stat label="Video decode" value={status.acceleration?.ffmpegHwaccel ?? "Unknown"} />
          <Stat label="AI Port" value={ap?.enabled == null ? "Unknown" : ap.enabled ? "Enabled" : "Disabled"} />
          <Stat label="Paired cameras" value={ap?.pairedCameras?.length ?? "Unknown"} />
        </dl>
      </article>
    </div>
  )
}

function Diagnostics({ cameras }: { cameras: CameraView[] }) {
  if (!cameras.length) return <p className="rounded-lg border bg-card p-4 text-sm text-muted-foreground">No paired camera diagnostics are available.</p>
  return (
    <div className="grid gap-3">
      {cameras.map((camera) => {
        const a = camera.analysisStream
        return (
          <article key={camera.id} className="space-y-3 rounded-lg border bg-card p-4">
            <div className="flex flex-wrap items-baseline justify-between gap-2">
              <h3 className="text-sm font-semibold">{camera.name}</h3>
              <span className="font-mono text-[11px] text-muted-foreground">{camera.id}</span>
            </div>
            <dl className="grid gap-2 sm:grid-cols-2 lg:grid-cols-4">
              <Stat label="Reader" value={a?.status ?? "Unknown"} />
              <Stat label="Reader generation" value={a?.readerGeneration ?? "Unknown"} />
              <Stat label="Reader restarts" value={a?.readerRestarts ?? "Unknown"} />
              <Stat label="Reader output" value={a?.readerOutputCondition ?? "Unknown"} />
              <Stat label="Reader loop stage" value={a?.readerLoopStage == null ? "Unknown" : `${a.readerLoopStage} · ${a.readerLoopStageAgeSeconds ?? "—"}s`} />
              <Stat label="Active frame operation" value={a?.readerActiveOperation ?? "None"} />
              <Stat label="Current processing time" value={a?.readerProcessingDurationMs == null ? "Unknown" : `${a.readerProcessingDurationMs}ms`} />
              <Stat label="FFmpeg output frame age" value={a?.readerOutputFrameAgeSeconds == null ? "Unknown" : `${a.readerOutputFrameAgeSeconds}s`} />
              <Stat label="Current reader FPS" value={a?.readerCurrentGenerationFps == null ? "Unknown" : `${a.readerCurrentGenerationFps} FPS`} />
              <Stat label="FFmpeg stdout wait" value={a?.readerStdoutReadWaitSeconds == null ? "Unknown" : `${a.readerStdoutReadWaitSeconds}s`} />
              <Stat label="Last reader exit" value={a?.readerLastExitSource ?? "Unknown"} />
              <Stat label="Reconnect to first frame" value={a?.readerLastReconnectDurationMs == null ? "Unknown" : `${a.readerLastReconnectDurationMs}ms`} />
              <Stat label="Current recovery wait" value={a?.readerRecoveryWaitSeconds == null ? "None" : `${a.readerRecoveryWaitSeconds}s`} />
              <Stat label="Last reader failure" value={a?.readerLastFailure ?? "None"} />
              <Stat label="Failed switches" value={a?.fallbackCount ?? "Unknown"} />
              <Stat label="Last frame age" value={a?.readerLastFrameAgeSeconds == null ? "Unknown" : `${a.readerLastFrameAgeSeconds}s`} />
              <Stat label="Relay video tag age" value={a?.readerSourceVideoTagAgeSeconds == null ? "Not observable" : `${a.readerSourceVideoTagAgeSeconds}s`} />
              <Stat label="Relay decoder queue" value={a?.readerRelayQueueDepth == null ? "Not applicable" : `${a.readerRelayQueueDepth} / ${a.readerRelayQueueCapacity ?? "—"} · ${a.readerRelayQueueBytes ?? "—"} bytes`} />
              <Stat label="Queue overflows" value={a?.readerQueueOverflows ?? "Unknown"} />
              <Stat label="Frames analyzed" value={a?.frameCount ?? "Unknown"} />
              <Stat label="Events emitted" value={a?.eventCount ?? "Unknown"} />
              <Stat label="YOLOX runs · failures" value={`${a?.inferenceCount ?? "—"} · ${a?.inferenceFailures ?? "—"}`} />
              <Stat label="YOLOX P50 / P95" value={`${a?.inferenceP50Ms ?? "—"} / ${a?.inferenceP95Ms ?? "—"} ms`} />
              <Stat label="Package successful / attempted" value={`${a?.packageInferenceCount ?? "—"} / ${a?.packageInferenceAttempts ?? "—"}`} />
              <Stat label="Package failures · last" value={`${a?.packageInferenceFailures ?? "—"} · ${a?.packageInferenceLastMs ?? "—"} ms`} />
              <Stat label="Package P50 / P95" value={`${a?.packageInferenceP50Ms ?? "—"} / ${a?.packageInferenceP95Ms ?? "—"} ms`} />
              <Stat label="LPR scans · failures" value={`${a?.lprInferenceCount ?? "—"} · ${a?.lprInferenceFailures ?? "—"}`} />
              <Stat label="LPR P50 / P95" value={`${a?.lprInferenceP50Ms ?? "—"} / ${a?.lprInferenceP95Ms ?? "—"} ms`} />
            </dl>
            <p className="text-xs text-muted-foreground">Reader restarts counts Reader generations, including normal process exits; use exit source and initiator to distinguish supervisor cleanup from process exit.</p>
            {a?.failure && <p className="text-xs text-destructive">Failure: {a.failure}</p>}
            {a?.switchFailure && <p className="text-xs text-destructive">Last switch: {a.switchFailure}</p>}
          </article>
        )
      })}
    </div>
  )
}

export function ManagementLoginDialog({ open, onOpenChange, configured, authenticated, onLogin, onLogout, error }: {
  open: boolean
  onOpenChange: (open: boolean) => void
  configured: boolean
  authenticated: boolean
  onLogin: (password: string) => Promise<void>
  onLogout: () => Promise<void>
  error: string
}) {
  const [password, setPassword] = useState("")
  const [busy, setBusy] = useState(false)

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!password || busy) return
    setBusy(true)
    try {
      await onLogin(password)
      setPassword("")
      onOpenChange(false)
    } catch {
      // The parent displays the generic, non-secret authentication error.
    } finally {
      setBusy(false)
    }
  }

  return (
    <Sheet open={open} onOpenChange={onOpenChange}>
      <SheetContent side="right" className="w-full sm:max-w-md">
        <SheetHeader>
          <SheetTitle>Dashboard management</SheetTitle>
          <SheetDescription>Configuration changes require HTTPS, a signed-in session, same-origin requests and CSRF validation.</SheetDescription>
        </SheetHeader>
        <div className="space-y-4 px-4 pb-4">
          {authenticated ? (
            <>
              <p className="text-sm text-muted-foreground">You are signed in. The session expires after eight hours.</p>
              <Button type="button" variant="outline" onClick={() => void onLogout()}>Sign out</Button>
            </>
          ) : configured ? (
            <form className="space-y-3" onSubmit={(event) => void submit(event)}>
              <label className="block space-y-1 text-sm">
                <span>Management password</span>
                <Input type="password" autoComplete="current-password" value={password} onChange={(event) => setPassword(event.target.value)} />
              </label>
              {error && <p role="alert" className="text-xs text-destructive">{error}</p>}
              <Button type="submit" disabled={!password || busy}>{busy ? "Signing in…" : "Sign in"}</Button>
            </form>
          ) : (
            <p className="text-sm text-muted-foreground">Management is disabled until WEB_MANAGEMENT_PASSWORD is configured.</p>
          )}
        </div>
      </SheetContent>
    </Sheet>
  )
}

export function Settings({ status, cameras, refreshProfiles, updateProfile, updateDefaults, authenticated, managementConfigured, managementError, onLogin, onLogout }: {
  status: KeystoneStatus
  cameras: CameraView[]
  refreshProfiles?: (deviceId: string) => Promise<void>
  updateProfile?: (request: ProfileUpdate) => Promise<ProfileApplyResult | void>
  updateDefaults?: (request: DefaultsUpdate) => Promise<DefaultsApplyResult | void>
  authenticated: boolean
  managementConfigured: boolean
  managementError: string
  onLogin: (password: string) => Promise<void>
  onLogout: () => Promise<void>
}) {
  const [tab, setTab] = useState<SettingsTab>("cameras")
  const [cameraId, setCameraId] = useState(cameras[0]?.id ?? "")
  const [loginOpen, setLoginOpen] = useState(false)
  const selectedCamera = cameras.find((camera) => camera.id === cameraId) ?? cameras[0]
  const configuredDefaults = status.aiport?.analysisDefaults?.effective
  const selected = TABS.find((item) => item.id === tab) ?? TABS[0]

  return (
    <section id="settings" className="scroll-mt-20 space-y-5">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <SectionHead title="Settings" meta={authenticated ? "Management session active" : "Read only until sign in"} />
        <Button type="button" variant={authenticated ? "outline" : "default"} size="sm" onClick={() => setLoginOpen(true)}>
          {authenticated ? "Management session" : "Sign in to manage"}
        </Button>
      </div>
      <div role="tablist" aria-label="Settings categories" className="flex gap-1 overflow-x-auto rounded-lg border bg-muted/30 p-1">
        {TABS.map(({ id, label, icon: Icon }) => (
          <button key={id} type="button" role="tab" aria-selected={tab === id} onClick={() => setTab(id)} className={`inline-flex shrink-0 items-center gap-2 rounded-md px-3 py-2 text-xs font-medium ${tab === id ? "bg-background text-foreground shadow-sm" : "text-muted-foreground hover:text-foreground"}`}>
            <Icon className="size-3.5" />{label}
          </button>
        ))}
      </div>
      {tab === "cameras" && (
        <div className="space-y-4">
          {cameras.length ? (
            <>
              <label className="block max-w-lg space-y-1 text-xs">
                <span>Camera</span>
                <select className="h-9 w-full rounded-lg border border-input bg-background px-2" value={selectedCamera?.id ?? ""} onChange={(event) => setCameraId(event.target.value)}>
                  {cameras.map((camera) => <option key={camera.id} value={camera.id}>{camera.name} · {camera.id}</option>)}
                </select>
              </label>
              {selectedCamera && <CameraAnalysisSettings key={selectedCamera.id} camera={selectedCamera} refresh={refreshProfiles} updateProfile={updateProfile} authenticated={authenticated} globalDefaults={configuredDefaults} />}
            </>
          ) : <p className="rounded-lg border bg-card p-4 text-sm text-muted-foreground">No paired cameras are available for configuration.</p>}
        </div>
      )}
      {tab === "defaults" && <GlobalDefaults aiport={status.aiport} authenticated={authenticated} onSave={async (value) => { if (!updateDefaults) throw new Error("Global defaults are unavailable."); return await updateDefaults(value) }} />}
      {tab === "runtime" && <ModelsRuntime status={status} />}
      {tab === "diagnostics" && <Diagnostics cameras={cameras} />}
      <ManagementLoginDialog open={loginOpen} onOpenChange={setLoginOpen} configured={managementConfigured} authenticated={authenticated} onLogin={onLogin} onLogout={onLogout} error={managementError} />
      <span className="sr-only" aria-live="polite">{selected.label} settings</span>
    </section>
  )
}
