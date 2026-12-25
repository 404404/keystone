import { useEffect, useMemo, useRef, useState } from "react"

import { Animals } from "@/components/animals"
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
import { useProfileOperations } from "@/hooks/use-profile-operations"
import { useNow, useTheme } from "@/hooks/use-theme"
import { animalCameras, type AnimalSummary } from "@/lib/animals"
import type { FeedItem, ServiceId } from "@/lib/derive"
import { deriveCameras, deriveServices, detectAcceleration, mergeFeed, overallHealth } from "@/lib/derive"
import { useI18n } from "@/lib/i18n"

export default function App() {
  const { t } = useI18n()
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
  const showAnimals = status.animalReview && !localHistory
  const [animals, setAnimals] = useState<AnimalSummary | null>()
  const services = useMemo(
    () => deriveServices(status, events, feed, showAnimals ? animals : undefined),
    [status, events, feed, showAnimals, animals],
  )
  const cameras = useMemo(() => deriveCameras(status), [status])
  const health = useMemo(() => overallHealth(services), [services])
  const accel = useMemo(() => detectAcceleration(status), [status])

  const [openServiceId, setOpenServiceId] = useState<ServiceId | null>(null)
  const [openEvent, setOpenEvent] = useState<FeedItem | null>(null)
  const [managementConfigured, setManagementConfigured] = useState(false)
  const [managementMode, setManagementMode] = useState<"password" | "trusted_lan" | "readonly">("readonly")
  const [httpManagement, setHttpManagement] = useState(false)
  const trustedAttempted = useRef(false)
  const [managementAuthenticated, setManagementAuthenticated] = useState(false)
  const [managementCsrf, setManagementCsrf] = useState("")
  const [managementError, setManagementError] = useState("")
  const openService = services.find((s) => s.id === openServiceId) ?? null

  useEffect(() => {
    let disposed = false
    const refreshSession = async () => {
      try {
        const response = await fetch("api/management/session", { cache: "no-store", headers: { "X-Keystone-Read": "1" } })
        if (!response.ok) return
        let session = await response.json() as {
          configured?: boolean; authenticated?: boolean; csrfToken?: string
          authMode?: string; canStartTrustedSession?: boolean; httpManagement?: boolean
        }
        if (disposed) return
        if (!session.authenticated && session.canStartTrustedSession && !trustedAttempted.current) {
          trustedAttempted.current = true
          const login = await fetch("api/management/trusted-session", {
            method: "POST", headers: { "Content-Type": "application/json" },
            body: "{}", cache: "no-store",
          })
          if (login.ok) session = { ...session, ...await login.json() }
        }
        if (disposed) return
        setManagementMode(!session.configured ? "readonly"
          : session.authMode === "trusted_lan"
            ? (session.canStartTrustedSession || session.authenticated ? "trusted_lan" : "readonly")
            : "password")
        setHttpManagement(Boolean(session.httpManagement))
        setManagementConfigured(Boolean(session.configured))
        setManagementAuthenticated(Boolean(session.authenticated))
        setManagementCsrf(session.authenticated ? (session.csrfToken ?? "") : "")
      } catch {
        if (!disposed) setManagementError("Management status is unavailable.")
      }
    }
    void refreshSession()
    const timer = window.setInterval(() => void refreshSession(), 60_000)
    return () => {
      disposed = true
      window.clearInterval(timer)
    }
  }, [])

  function expireManagementSession() {
    setManagementAuthenticated(false)
    setManagementCsrf("")
    setManagementError("Session expired. Sign in again to continue.")
  }

  const profileOperations = useProfileOperations(managementAuthenticated, expireManagementSession, data.refresh)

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
      setManagementError("")
    } catch {
      setManagementError("Sign in failed. Confirm HTTPS access and the management password.")
      throw new Error("Management sign in failed")
    }
  }

  async function startTrustedManagement() {
    setManagementError("")
    const response = await fetch("api/management/trusted-session", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: "{}", cache: "no-store",
    })
    if (!response.ok) {
      setManagementError("Trusted LAN access was denied.")
      throw new Error("Trusted LAN access denied")
    }
    const session = await response.json() as { csrfToken: string }
    setManagementCsrf(session.csrfToken)
    setManagementAuthenticated(true)
  }

  async function logoutManagement() {
    try {
      const response = await fetch("api/management/session", {
        method: "DELETE",
        headers: { "X-CSRF-Token": managementCsrf },
        cache: "no-store",
      })
      if (response.status === 401) {
        expireManagementSession()
        return
      }
      if (!response.ok) throw new Error("logout failed")
      setManagementAuthenticated(false)
      setManagementCsrf("")
      setManagementError("")
    } catch {
      setManagementError("Sign out failed. Check the secure connection and retry.")
      throw new Error("Management sign out failed")
    }
  }

  async function refreshOnvifProfiles(deviceId: string) {
    const response = await fetch("api/onvif/profiles/refresh", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-CSRF-Token": managementCsrf },
      body: JSON.stringify({ deviceId }),
      cache: "no-store",
    })
    if (!response.ok) throw new Error(`http_${response.status}`)
    await data.refresh()
    history.refresh()
  }

  async function updateAnalysisProfile(request: ProfileUpdate) {
    let response: Response
    try {
      response = await fetch("api/analysis/profile", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": managementCsrf },
        body: JSON.stringify(request),
        cache: "no-store",
      })
    } catch {
      // The server may have accepted the request before the connection failed.
      profileOperations.track(request.deviceId, null)
      await data.refresh()
      return { status: "unconfirmed" }
    }
    if (!response.ok) {
      if (response.status === 401) expireManagementSession()
      await data.refresh()
      throw new Error(`http_${response.status}`)
    }
    let result: { active?: boolean; mode?: string; readerRestarted?: boolean; status?: string; accepted?: boolean; operationId?: string }
    try {
      result = await response.json()
    } catch {
      profileOperations.track(request.deviceId, null)
      await data.refresh()
      return { status: "unconfirmed" }
    }
    if (response.status === 202) {
      const id = typeof result.operationId === "string" && /^[0-9a-f]{32}$/.test(result.operationId)
        ? result.operationId : null
      profileOperations.track(request.deviceId, id)
      return { status: id ? "queued" : "unconfirmed" }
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
    if (!response.ok) {
      if (response.status === 401) expireManagementSession()
      throw new Error(`http_${response.status}`)
    }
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
          managementConfigured={managementConfigured}
          managementMode={managementMode}
          httpManagement={httpManagement}
          managementAuthenticated={managementAuthenticated}
          managementError={managementError}
          onLogin={loginManagement}
          onTrustedLogin={startTrustedManagement}
          onLogout={logoutManagement}
          sections={[
            { id: "services", label: t("Services"), tone: health.tone === "ok" ? undefined : health.tone },
            { id: "cameras", label: t("Cameras") },
            ...(showAnimals ? [{ id: "animals", label: t("Animals") }] : []),
            { id: "settings", label: t("Settings") },
            { id: "activity", label: t("Activity"), count: history.counts?.all },
          ]}
        />
        {httpManagement && window.location.protocol === "http:" && (
          <p role="alert" className="mx-auto max-w-[1200px] px-4 py-2 text-sm text-destructive sm:px-6">
            {t("HTTP management sends session data without encryption.")}
          </p>
        )}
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
            authenticated={managementAuthenticated}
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
            profileOperations={profileOperations}
            updateDefaults={data.connection === "live" && managementAuthenticated ? updateAnalysisDefaults : undefined}
            authenticated={managementAuthenticated}
          />
          {showAnimals && <Animals onSummary={setAnimals} cameras={animalCameras(status.cameras, cameras, feed)} refreshAt={data.lastUpdated} />}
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
