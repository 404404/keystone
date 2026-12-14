import { useEffect, useMemo, useState } from "react"

import { Activity } from "@/components/activity"
import { Cameras } from "@/components/cameras"
import type { ProfileUpdate } from "@/components/cameras"
import { EventSheet } from "@/components/event-sheet"
import { Overview } from "@/components/overview"
import { Settings } from "@/components/settings"
import { ServiceSheet, Services } from "@/components/services"
import { SiteFooter } from "@/components/site-footer"
import { SiteHeader } from "@/components/site-header"
import { TooltipProvider } from "@/components/ui/tooltip"
import { useActivityHistory } from "@/hooks/use-activity-history"
import { useKeystoneData } from "@/hooks/use-keystone-data"
import { useNow, useTheme } from "@/hooks/use-theme"
import type { FeedItem, ServiceId } from "@/lib/derive"
import { deriveCameras, deriveServices, detectAcceleration, mergeFeed, overallHealth } from "@/lib/derive"

export default function App() {
  const data = useKeystoneData()
  const { preference, setPreference } = useTheme()
  const clock = useNow(1000)
  const { status, events, activity } = data

  // A static snapshot renders relative times against when it was captured, not today.
  const now = data.connection === "snapshot" && data.generatedAt ? data.generatedAt : clock

  const feed = useMemo(() => mergeFeed(events, activity, status.cameras), [events, activity, status.cameras])
  const localHistory = Boolean(data.demo) || data.connection === "snapshot"
  const historyTime = data.connection === "snapshot" ? now : data.lastUpdated ?? now
  const history = useActivityHistory(localHistory, feed, status.cameras, historyTime, data.live, data.refresh)
  const services = useMemo(() => deriveServices(status, events, feed), [status, events, feed])
  const cameras = useMemo(() => deriveCameras(status), [status])
  const health = useMemo(() => overallHealth(services), [services])
  const accel = useMemo(() => detectAcceleration(status), [status])

  const [openServiceId, setOpenServiceId] = useState<ServiceId | null>(null)
  const [openEvent, setOpenEvent] = useState<FeedItem | null>(null)
  const [managementConfigured, setManagementConfigured] = useState(false)
  const [managementAuthenticated, setManagementAuthenticated] = useState(false)
  const [managementCsrf, setManagementCsrf] = useState("")
  const [managementError, setManagementError] = useState("")
  const openService = services.find((s) => s.id === openServiceId) ?? null

  useEffect(() => {
    void fetch("api/management/session", { cache: "no-store" })
      .then(async (response) => response.ok ? response.json() as Promise<{ configured?: boolean; authenticated?: boolean; csrfToken?: string }> : null)
      .then((session) => {
        if (!session) return
        setManagementConfigured(Boolean(session.configured))
        setManagementAuthenticated(Boolean(session.authenticated))
        setManagementCsrf(session.csrfToken ?? "")
      })
      .catch(() => setManagementError("Management status is unavailable."))
  }, [])

  async function loginManagement(password: string) {
    setManagementError("")
    try {
      const response = await fetch("api/management/session", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ password }),
        cache: "no-store",
      })
      if (!response.ok) throw new Error("login failed")
      const session = await response.json() as { csrfToken: string }
      setManagementCsrf(session.csrfToken)
      setManagementAuthenticated(true)
    } catch {
      setManagementError("Sign in failed. Confirm HTTPS access and the management password.")
      throw new Error("Management sign in failed")
    }
  }

  async function logoutManagement() {
    try {
      await fetch("api/management/session", {
        method: "DELETE",
        headers: { "X-CSRF-Token": managementCsrf },
        cache: "no-store",
      })
    } finally {
      setManagementAuthenticated(false)
      setManagementCsrf("")
    }
  }

  async function refreshOnvifProfiles(deviceId: string) {
    const response = await fetch("api/onvif/profiles/refresh", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-CSRF-Token": managementCsrf },
      body: JSON.stringify({ deviceId }),
      cache: "no-store",
    })
    if (!response.ok) throw new Error(`Profile refresh returned HTTP ${response.status}`)
    await data.refresh()
    history.refresh()
  }

  async function updateAnalysisProfile(request: ProfileUpdate) {
    const response = await fetch("api/analysis/profile", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-CSRF-Token": managementCsrf },
      body: JSON.stringify(request),
      cache: "no-store",
    })
    if (!response.ok) {
      const message = (await response.text()).slice(0, 240) || `Analysis settings returned HTTP ${response.status}`
      await data.refresh()
      throw new Error(message)
    }
    let result = await response.json() as { active?: boolean; mode?: string; readerRestarted?: boolean; status?: string; accepted?: boolean; operationId?: string }
    if (response.status === 202 && result.operationId) {
      const deadline = Date.now() + 195_000
      while (Date.now() < deadline) {
        await new Promise((resolve) => window.setTimeout(resolve, 1500))
        const operationResponse = await fetch(`api/analysis/profile/operations/${encodeURIComponent(result.operationId)}`, {
          headers: { "X-CSRF-Token": managementCsrf },
          cache: "no-store",
        })
        if (!operationResponse.ok) throw new Error(`Analysis operation status returned HTTP ${operationResponse.status}`)
        const operation = await operationResponse.json() as {
          status?: string
          error?: string
          result?: typeof result
        }
        await data.refresh()
        if (operation.status === "failed") throw new Error(operation.error ?? "Analysis profile operation failed.")
        if (operation.status === "succeeded" && operation.result) {
          result = operation.result
          break
        }
      }
      if (result.accepted) throw new Error("Analysis profile operation is still running. Check camera status before retrying.")
    }
    await data.refresh()
    history.refresh()
    return result
  }

  async function updateAnalysisDefaults(request: {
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
  }) {
    const response = await fetch("api/analysis/defaults", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-CSRF-Token": managementCsrf },
      body: JSON.stringify(request),
      cache: "no-store",
    })
    if (!response.ok) throw new Error((await response.text()).slice(0, 240) || `Global defaults returned HTTP ${response.status}`)
    const result = await response.json() as { restartedCameras?: string[] }
    await data.refresh()
    history.refresh()
    return result
  }

  const appName = String(status.app || "Keystone")
  const consoleName = String(status.control?.consoleName ?? "").trim()
  useEffect(() => {
    const prefix = health.tone === "error" ? "● " : ""
    document.title = `${prefix}${appName}${consoleName ? ` · ${consoleName}` : ""}`
  }, [appName, consoleName, health.tone])

  return (
    <TooltipProvider delayDuration={200}>
      <div className="min-h-svh">
        <SiteHeader
          appName={appName}
          version={String(status.version || "—")}
          accel={accel}
          connection={data.connection}
          live={data.live}
          setLive={data.setLive}
          lastUpdated={data.lastUpdated}
          refresh={() => { data.refresh(); history.refresh() }}
          theme={preference}
          setTheme={setPreference}
          sections={[
            { id: "services", label: "Services", tone: health.tone === "ok" ? undefined : health.tone },
            { id: "cameras", label: "Cameras" },
            { id: "settings", label: "Settings" },
            { id: "activity", label: "Activity", count: history.counts?.all },
          ]}
        />
        <main className="mx-auto max-w-[1200px] space-y-12 px-4 pb-16 sm:px-6">
          <Overview
            status={status}
            health={health}
            cameras={cameras}
            history={data.history}
            lastUpdated={data.lastUpdated}
            generatedAt={data.connection === "snapshot" ? data.generatedAt : null}
            demo={Boolean(data.demo)}
            accel={accel}
            now={now}
            onOpenService={(s) => setOpenServiceId(s.id)}
          />
          <Services services={services} onOpen={(s) => setOpenServiceId(s.id)} />
          <Cameras
            cameras={cameras}
            aiportEnabled={Boolean(status.aiport?.enabled)}
            range={localHistory || history.fallback ? null : history.range}
            cameraCounts={history.cameraCounts}
            incomplete={history.incomplete}
          />
          <Settings
            status={status}
            cameras={cameras}
            refreshProfiles={data.connection === "live" && managementAuthenticated ? refreshOnvifProfiles : undefined}
            updateProfile={data.connection === "live" && managementAuthenticated ? updateAnalysisProfile : undefined}
            updateDefaults={data.connection === "live" && managementAuthenticated ? updateAnalysisDefaults : undefined}
            authenticated={managementAuthenticated}
            managementConfigured={managementConfigured}
            managementError={managementError}
            onLogin={loginManagement}
            onLogout={logoutManagement}
          />
          <Activity
            history={history}
            now={now}
            onOpen={setOpenEvent}
          />
        </main>
        <SiteFooter
          appName={appName}
          version={String(status.version || "")}
          snapshot={data.connection === "snapshot"}
          demoLink={data.demo ? (data.demo.link ?? null) : undefined}
        />
      </div>
      <ServiceSheet service={openService} onOpenChange={(open) => !open && setOpenServiceId(null)} />
      <EventSheet item={openEvent} onOpenChange={(open) => !open && setOpenEvent(null)} />
    </TooltipProvider>
  )
}
