import assert from "node:assert/strict"
import { createServer } from "node:http"
import { mkdir, readFile } from "node:fs/promises"
import { join } from "node:path"
import { chromium } from "playwright"

const bundlePath = new URL("../src/keystone/ui/index.html", import.meta.url)
const initialHtml = await readFile(bundlePath, "utf8")
const screenshotDir = process.env.DASHBOARD_SCREENSHOT_DIR
const state = {
  app: "Keystone Dashboard Fixture",
  version: "test-only",
  aiport: {
    enabled: true,
    pairedCameras: [{
      deviceId: "CAMERA_FIXTURE_01",
      name: "Synthetic Test Camera",
      width: 1920,
      height: 1080,
      fps: 25,
      relayRunning: true,
      framesAnalyzed: 12,
      eventsEmitted: 0,
      enabledTypes: ["person"],
      channels: { video1: { connected: true, bytesSent: 1024, streamName: "video1" } },
      profileDiscovery: {
        status: "ready",
        lastRefresh: "2026-01-01T00:00:00Z",
        protectDeclared: { width: 1920, height: 1080, fps: 25, audio: true },
        observedPaired: { codec: "h264", width: 1920, height: 1080, fps: 25, sampleSeconds: 4 },
        profiles: [{
          name: "Fixture low profile",
          token: "fixture-profile-token",
          discovered: true,
          sourceMatched: true,
          playable: true,
          status: "playable",
          eligibilityReason: null,
          viewCompatible: true,
          selected: false,
          active: false,
          encoding: "H264",
          width: 640,
          height: 360,
          fps: 10,
          bitrateKbps: 512,
          audio: false,
          playback: { status: "playable", transport: "tcp", mediaPackets: 32, keyFrameObserved: true, decodedFrames: 1 },
          observed: { codec: "h264", width: 640, height: 360, fps: 10, bitrateKbps: 500 },
        }],
      },
      analysisStream: {
        schemaVersion: 1,
        mode: "follow_protect",
        status: "active",
        readerRunning: true,
        readerTaskRunning: true,
        readerProcessAlive: true,
        declared: { width: 1920, height: 1080, fps: 25 },
        observed: { codec: "h264", width: 1920, height: 1080, fps: 25 },
        analysisResolution: { width: 960, height: 540 },
        analysisMaxWidth: 960,
        analysisFpsTarget: 1,
        analysisFpsObserved: 1.04,
        analysisConsumerFpsObserved: 0.54,
        inferenceFpsObserved: 0.13,
        analysisFramesReceived: 100,
        analysisFramesCompleted: 54,
        analysisFramesInFlight: 1,
        analysisQueueDepth: 0,
        analysisFramesDropped: 45,
        analysisFramesDroppedByReason: { dropped_oldest: 45 },
        decoderBackend: "software",
        inferenceProvider: "CPUExecutionProvider",
        modelReady: true,
        configuredAnalysisFps: null,
        configuredAnalysisMaxWidth: null,
        configuredSnapshotMaxWidth: null,
        effectiveSnapshotMaxWidth: 0,
        effectivePackageDetection: false,
        effectiveLprProvider: "native",
        configuredPackageDetection: null,
        configuredLprProvider: null,
        inferenceCount: 12,
        inferenceFailures: 0,
        basicEventEvidence: {
          supported: ["person", "vehicle", "animal"],
          enabled: ["person", "vehicle"],
          recognized: { person: 3, vehicle: 2, animal: 0 },
          sentEnter: { person: 1, vehicle: 1, animal: 0 },
          protectReceived: null,
          recordingVerified: null,
        },
        streamMismatch: true,
        streamMismatchFields: { codec: false, width: false, height: false, fps: false, bitrateKbps: true },
        streamStructuralMismatch: false,
        streamAdvisoryFields: { bitrateKbps: true },
      },
    }],
    analysisDefaults: {
      configured: {},
      effective: {
        detectFps: 1,
        maxWidth: 640,
        snapshotMaxWidth: 0,
        packageEnabled: true,
        lprProvider: "native",
      },
    },
    packageDetection: { enabled: true, ready: false, state: "unloaded", scansRun: 0, scanIntervalSeconds: 2 },
    licensePlateRecognition: true,
  },
  worker: { enabled: false },
}

let profileUpdate = null
let profileUpdateCount = 0
let profileUpdateCsrf = null
let profileOperationCsrf = null
let profileOperationOrigin = null
let profileOperationFetchSite = null
let logoutCsrfToken = null
let failNextLogout = false
let expireNextOperationPoll = false
let profileRefresh = null
let profileRefreshCsrf = null
let defaultsUpdate = null
let defaultsUpdateCsrf = null
let mainOrigin = ""
let attackerOrigin = ""
const html = initialHtml.replace(
  "<!--keystone:initial-data-->",
  `<script id="keystone-initial-data" type="application/json">${JSON.stringify({
    generatedAt: Date.now(), status: state, events: [], activity: [],
  })}</script>`,
)
assert.notEqual(html, initialHtml, "built Dashboard must contain its initial-data marker")

const server = createServer(async (request, response) => {
  const url = new URL(request.url ?? "/", "http://127.0.0.1")
  response.setHeader("Cache-Control", "no-store")
  if (url.pathname === "/api/status") {
    response.writeHead(200, { "Content-Type": "application/json" })
    response.end(JSON.stringify(state))
    return
  }
  if (url.pathname === "/api/events" || url.pathname === "/api/activity") {
    response.writeHead(200, { "Content-Type": "application/json" })
    response.end(JSON.stringify(url.pathname.endsWith("events") ? { events: [] } : { activity: [] }))
    return
  }
  if (url.pathname === "/api/management/session" && request.method === "GET") {
    const authenticated = state.managementAuthenticated === true
      && /(?:^|;\s*)keystone_management=fixture-session(?:;|$)/.test(request.headers.cookie ?? "")
    response.writeHead(200, { "Content-Type": "application/json" })
    response.end(JSON.stringify({ configured: true, authenticated, csrfToken: authenticated ? "fixture-csrf-token" : undefined }))
    return
  }
  if (url.pathname === "/api/management/session" && request.method === "POST") {
    const chunks = []
    for await (const chunk of request) chunks.push(chunk)
    const body = JSON.parse(Buffer.concat(chunks).toString("utf8"))
    if (body.password !== "synthetic-correct-password") {
      response.writeHead(401, { "Content-Type": "application/json" })
      response.end(JSON.stringify({ error: "unauthorized" }))
      return
    }
    state.managementAuthenticated = true
    response.setHeader("Set-Cookie", "keystone_management=fixture-session; HttpOnly; SameSite=Lax; Path=/")
    response.writeHead(200, { "Content-Type": "application/json" })
    response.end(JSON.stringify({ authenticated: true, csrfToken: "fixture-csrf-token" }))
    return
  }
  if (url.pathname === "/api/management/session" && request.method === "DELETE") {
    logoutCsrfToken = request.headers["x-csrf-token"]
    if (failNextLogout) {
      failNextLogout = false
      response.writeHead(503, { "Content-Type": "application/json" })
      response.end(JSON.stringify({ error: "service_unavailable" }))
      return
    }
    state.managementAuthenticated = false
    response.setHeader("Set-Cookie", "keystone_management=; Max-Age=0; HttpOnly; SameSite=Lax; Path=/")
    response.writeHead(200, { "Content-Type": "application/json" })
    response.end(JSON.stringify({ authenticated: false }))
    return
  }
  if (url.pathname === "/api/analysis/profile" && request.method === "POST") {
    const chunks = []
    for await (const chunk of request) chunks.push(chunk)
    profileUpdate = JSON.parse(Buffer.concat(chunks).toString("utf8"))
    profileUpdateCount += 1
    profileUpdateCsrf = request.headers["x-csrf-token"]
    response.writeHead(202, { "Content-Type": "application/json" })
    response.end(JSON.stringify({ accepted: true, operationId: "0123456789abcdef0123456789abcdef", status: "queued" }))
    return
  }
  if (url.pathname === "/api/analysis/profile/operations/0123456789abcdef0123456789abcdef" && request.method === "GET") {
    profileOperationCsrf = request.headers["x-csrf-token"]
    profileOperationOrigin = request.headers.origin
    profileOperationFetchSite = request.headers["sec-fetch-site"]
    if (profileOperationOrigin === attackerOrigin) {
      response.setHeader("Access-Control-Allow-Origin", attackerOrigin)
      response.setHeader("Access-Control-Allow-Credentials", "true")
      response.setHeader("Vary", "Origin")
    }
    const sameOrigin = profileOperationFetchSite === "same-origin"
      && (!profileOperationOrigin || profileOperationOrigin === mainOrigin)
    const hasSession = /(?:^|;\s*)keystone_management=fixture-session(?:;|$)/.test(request.headers.cookie ?? "")
    if (!sameOrigin) {
      response.writeHead(403, { "Content-Type": "application/json" })
      response.end(JSON.stringify({ error: "same_origin_required" }))
      return
    }
    if (!hasSession || !state.managementAuthenticated) {
      response.writeHead(401, { "Content-Type": "application/json" })
      response.end(JSON.stringify({ error: "unauthorized" }))
      return
    }
    const analysis = state.aiport.pairedCameras[0].analysisStream
    analysis.mode = profileUpdate?.profileToken ? "profile" : "follow_protect"
    analysis.selectedProfileToken = profileUpdate?.profileToken ?? null
    analysis.activeProfileToken = profileUpdate?.profileToken ?? null
    if (expireNextOperationPoll) {
      expireNextOperationPoll = false
      state.managementAuthenticated = false
      response.writeHead(401, { "Content-Type": "application/json" })
      response.end(JSON.stringify({ error: "unauthorized" }))
      return
    }
    response.writeHead(200, { "Content-Type": "application/json" })
    response.end(JSON.stringify({ status: "succeeded", result: { ok: true, mode: analysis.mode, active: true } }))
    return
  }
  if (url.pathname === "/__fixture/expire-next-operation-poll" && request.method === "POST") {
    expireNextOperationPoll = true
    response.writeHead(204)
    response.end()
    return
  }
  if (url.pathname === "/__fixture/fail-next-logout" && request.method === "POST") {
    failNextLogout = true
    response.writeHead(204)
    response.end()
    return
  }
  if (url.pathname === "/__browser-operation-read" && request.method === "GET") {
    const origin = request.headers.origin ?? ""
    const fetchSite = request.headers["sec-fetch-site"] ?? ""
    const sameOrigin = fetchSite === "same-origin" && (!origin || origin === mainOrigin)
    const hasSession = /(?:^|;\s*)keystone_management=fixture-session(?:;|$)/.test(request.headers.cookie ?? "")
    const status = !sameOrigin ? 403 : hasSession ? 200 : 401
    response.writeHead(status, { "Content-Type": "application/json" })
    response.end(JSON.stringify({ status }))
    return
  }
  if (url.pathname === "/api/onvif/profiles/refresh" && request.method === "POST") {
    const chunks = []
    for await (const chunk of request) chunks.push(chunk)
    profileRefresh = JSON.parse(Buffer.concat(chunks).toString("utf8"))
    profileRefreshCsrf = request.headers["x-csrf-token"]
    response.writeHead(200, { "Content-Type": "application/json" })
    response.end(JSON.stringify({ ok: true }))
    return
  }
  if (url.pathname === "/api/analysis/defaults" && request.method === "POST") {
    const chunks = []
    for await (const chunk of request) chunks.push(chunk)
    defaultsUpdate = JSON.parse(Buffer.concat(chunks).toString("utf8"))
    defaultsUpdateCsrf = request.headers["x-csrf-token"]
    response.writeHead(200, { "Content-Type": "application/json" })
    response.end(JSON.stringify({ ok: true, restartedCameras: [] }))
    return
  }
  response.writeHead(url.pathname === "/" ? 200 : 404, {
    "Content-Type": url.pathname === "/" ? "text/html; charset=utf-8" : "text/plain",
  })
  response.end(url.pathname === "/" ? html : "not found")
})

await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve))
const address = server.address()
assert(address && typeof address === "object")
mainOrigin = "http://127.0.0.1:" + address.port
const attackerServer = createServer((_request, response) => {
  response.writeHead(200, { "Content-Type": "text/html; charset=utf-8" })
  response.end("<!doctype html><html><body>Cross-origin test page</body></html>")
})
await new Promise((resolve) => attackerServer.listen(0, "127.0.0.1", resolve))
const attackerAddress = attackerServer.address()
assert(attackerAddress && typeof attackerAddress === "object")
attackerOrigin = "http://attacker.test:" + attackerAddress.port
if (screenshotDir) await mkdir(screenshotDir, { recursive: true })
const browser = await chromium.launch({
  headless: true,
  args: ["--no-sandbox", "--host-resolver-rules=MAP attacker.test 127.0.0.1"],
})
try {
  const context = await browser.newContext({ viewport: { width: 1280, height: 900 } })
  const page = await context.newPage()
  await page.goto(`http://127.0.0.1:${address.port}/`, { waitUntil: "domcontentloaded" })
  await page.getByRole("heading", { name: "Settings" }).waitFor()
  await page.getByRole("tab", { name: "Camera Settings" }).click()
  await page.getByText("Fixture low profile", { exact: true }).waitFor()
  await page.getByText("Playable", { exact: true }).first().waitFor()
  await page.getByText("Bitrate differs (advisory)", { exact: false }).waitFor()
  await page.getByText("Structural mismatch:", { exact: false }).waitFor()
  const analysisMetrics = page.locator("p").filter({ hasText: "Consumer completed FPS:" })
  assert((await analysisMetrics.textContent())?.includes("Reader output FPS: 1.04"))
  assert((await analysisMetrics.textContent())?.includes("Consumer completed FPS: 0.54"))
  assert((await analysisMetrics.textContent())?.includes("YOLOX inference FPS: 0.13"))
  assert.equal(await page.getByLabel("Analysis Profile").isDisabled(), true)

  await page.getByRole("button", { name: "Password Protected" }).click()
  await page.getByLabel("Management password").fill("synthetic-rejected-password")
  await page.getByRole("button", { name: "Sign in", exact: true }).click()
  await page.getByRole("alert").getByText("Sign in failed. Confirm HTTPS access and the management password.").waitFor()
  if (screenshotDir) {
    await page.screenshot({ path: join(screenshotDir, "management-login-error-1280.png"), fullPage: true })
  }
  await page.getByLabel("Management password").fill("synthetic-correct-password")
  await page.getByRole("button", { name: "Sign in", exact: true }).click()
  await page.getByRole("button", { name: "Management session", exact: true }).waitFor()

  const authenticatedRead = await page.evaluate(async () => (await fetch("/__browser-operation-read")).status)
  assert.equal(authenticatedRead, 200, "same-origin GET with a management cookie should be accepted")
  const attackerPage = await page.context().newPage()
  const crossSiteRead = attackerPage.waitForResponse((response) =>
    new URL(response.url()).pathname === "/api/analysis/profile/operations/0123456789abcdef0123456789abcdef",
  )
  await attackerPage.goto(attackerOrigin, { waitUntil: "domcontentloaded" })
  const crossSiteResponse = await attackerPage.evaluate(async (target) => {
    try {
      return (await fetch(target + "/api/analysis/profile/operations/0123456789abcdef0123456789abcdef", { credentials: "include" })).status
    } catch {
      return null
    }
  }, mainOrigin)
  const crossSiteNetworkResponse = await crossSiteRead
  assert.equal(crossSiteNetworkResponse.status(), 403, "cross-site browser GET must be rejected")
  const crossSiteHeaders = await crossSiteNetworkResponse.request().allHeaders()
  assert.equal(crossSiteHeaders["sec-fetch-site"], "cross-site")
  assert.equal(crossSiteHeaders.origin, attackerOrigin)
  assert.equal(crossSiteResponse, 403)
  await attackerPage.close()

  const anonymousContext = await browser.newContext()
  const anonymousPage = await anonymousContext.newPage()
  await anonymousPage.goto(mainOrigin, { waitUntil: "domcontentloaded" })
  const anonymousRead = await anonymousPage.evaluate(async () => (await fetch("/__browser-operation-read")).status)
  assert.equal(anonymousRead, 401, "same-origin GET without a management session must be rejected")
  await anonymousContext.close()

  const profileRefreshResponse = page.waitForResponse((response) => {
    const request = response.request()
    return new URL(response.url()).pathname === "/api/onvif/profiles/refresh" && request.method() === "POST"
  })
  await page.getByRole("button", { name: "Refresh profiles", exact: true }).click()
  await profileRefreshResponse
  assert.deepEqual(profileRefresh, { deviceId: "CAMERA_FIXTURE_01" })
  assert.equal(profileRefreshCsrf, "fixture-csrf-token")
  await page.getByLabel("Analysis Profile").selectOption("fixture-profile-token")
  const profileUpdateResponse = page.waitForResponse((response) => {
    const request = response.request()
    return new URL(response.url()).pathname === "/api/analysis/profile" && request.method() === "POST"
  })
  const profileOperationResponse = page.waitForResponse((response) => {
    const request = response.request()
    return new URL(response.url()).pathname === "/api/analysis/profile/operations/0123456789abcdef0123456789abcdef"
      && request.method() === "GET"
  })
  await page.getByRole("button", { name: "Apply settings" }).click()
  await profileUpdateResponse
  await profileOperationResponse
  assert.equal(profileUpdate?.profileToken, "fixture-profile-token")
  assert.equal(profileUpdate?.deviceId, "CAMERA_FIXTURE_01")
  assert.equal(profileUpdateCsrf, "fixture-csrf-token")
  assert.equal(profileOperationCsrf, undefined)
  assert.equal(profileOperationOrigin, undefined)
  assert.equal(profileOperationFetchSite, "same-origin")
  await page.getByText("Analysis settings updated.").waitFor()
  assert.equal(await page.getByLabel("Analysis Profile").inputValue(), "fixture-profile-token")

  // A session can expire while a long profile operation is being polled.
  // The UI must stop polling, show a localized session error and let the user
  // sign in again instead of presenting a generic server error.
  await page.evaluate(async () => {
    await fetch("/__fixture/expire-next-operation-poll", { method: "POST" })
  })
  await page.getByLabel("Analysis Profile").selectOption("")
  const expiredProfileUpdate = page.waitForResponse((response) => {
    const request = response.request()
    return new URL(response.url()).pathname === "/api/analysis/profile" && request.method() === "POST"
  })
  const expiredOperationPoll = page.waitForResponse((response) => {
    const request = response.request()
    return new URL(response.url()).pathname === "/api/analysis/profile/operations/0123456789abcdef0123456789abcdef"
      && request.method() === "GET"
      && response.status() === 401
  })
  await page.getByRole("button", { name: "Apply settings" }).click()
  await expiredProfileUpdate
  await expiredOperationPoll
  await page.getByRole("button", { name: "Password Protected" }).click()
  await page.getByRole("alert").getByText("Session expired. Sign in again to continue.").waitFor()
  await page.getByLabel("Management password").fill("synthetic-correct-password")
  await page.getByRole("button", { name: "Sign in", exact: true }).click()
  await page.getByRole("button", { name: "Management session", exact: true }).waitFor()
  await page.getByText("Analysis settings updated.").waitFor()
  assert.equal(profileUpdateCount, 2, "reauthentication must resume the existing operation without resubmitting")
  const operationPath = "**/api/analysis/profile/operations/0123456789abcdef0123456789abcdef"
  await page.route(operationPath, (route) => route.abort("failed"))
  await page.getByLabel("Analysis Profile").selectOption("fixture-profile-token")
  await page.getByRole("button", { name: "Apply settings" }).click()
  await page.getByText("Operation status is unconfirmed. Check the current settings before retrying.").waitFor()
  assert.equal(await page.getByRole("button", { name: "Apply settings" }).isDisabled(), true)
  await page.unroute(operationPath)
  await page.getByRole("button", { name: "Check operation status" }).click()
  await page.getByText("Analysis settings updated.").waitFor()
  assert.equal(profileUpdateCount, 3, "retrying status must not submit another switch")
  await page.getByRole("button", { name: "Management session", exact: true }).click()
  await page.evaluate(async () => {
    await fetch("/__fixture/fail-next-logout", { method: "POST" })
  })
  await page.getByRole("button", { name: "Sign out", exact: true }).click()
  await page.getByRole("alert").getByText("Sign out failed. Check the secure connection and retry.").waitFor()
  await page.getByRole("button", { name: "Sign out", exact: true }).waitFor()
  await page.getByRole("button", { name: "Sign out", exact: true }).click()
  await page.getByRole("button", { name: "Password Protected", exact: true }).waitFor()
  assert.equal(logoutCsrfToken, "fixture-csrf-token")
  await page.getByRole("button", { name: "Password Protected", exact: true }).click()
  await page.getByLabel("Management password").fill("synthetic-correct-password")
  await page.getByRole("button", { name: "Sign in", exact: true }).click()
  await page.getByRole("button", { name: "Management session", exact: true }).waitFor()

  await page.getByRole("tab", { name: "Global Defaults" }).click()
  await page.getByText("Global analysis defaults").waitFor()
  await page.getByLabel("Analysis max width").fill("768")
  const defaultsResponse = page.waitForResponse((response) => {
    const request = response.request()
    return new URL(response.url()).pathname === "/api/analysis/defaults" && request.method() === "POST"
  })
  await page.getByRole("button", { name: "Apply defaults" }).click()
  await defaultsResponse
  assert.equal(defaultsUpdate?.maxWidth, 768)
  assert.equal(defaultsUpdateCsrf, "fixture-csrf-token")

  await page.getByRole("tab", { name: "Models / Runtime" }).click()
  await page.getByRole("heading", { name: "Object detector", exact: true }).waitFor()
  await page.getByRole("tab", { name: "Diagnostics" }).click()
  await page.getByText("Reader generation", { exact: true }).waitFor()
  await page.getByRole("tab", { name: "Camera Settings" }).click()
  await page.getByText("Actual analysis frame:").waitFor()
  await page.getByText("Basic event evidence", { exact: true }).waitFor()
  assert(await page.getByText(/Recognized: 3.*Sent enter events: 1/).isVisible())
  assert(await page.getByText("Protect receipt and recording verification: unknown").isVisible())

  // Locale is persistent and changing it does not clear the management session.
  await page.getByRole("button", { name: "Language" }).click()
  await page.getByRole("menuitemradio", { name: "简体中文" }).click()
  await page.getByRole("heading", { name: "设置" }).waitFor()
  await page.getByRole("button", { name: "管理会话" }).waitFor()
  await page.getByText("UniFi Protect 本地 AI Key", { exact: true }).waitFor()
  await page.getByText("等待采用", { exact: true }).first().waitFor()
  await page.getByRole("radio", { name: /^全部/ }).waitFor()
  if (screenshotDir) {
    await page.screenshot({ path: join(screenshotDir, "settings-zh-CN-1280.png"), fullPage: true })
  }
  await page.reload({ waitUntil: "domcontentloaded" })
  await page.getByRole("heading", { name: "设置" }).waitFor()
  await page.getByRole("button", { name: "管理会话" }).waitFor()
  await page.getByRole("button", { name: "语言" }).click()
  await page.getByRole("menuitemradio", { name: "繁體中文" }).click()
  await page.getByRole("heading", { name: "設定" }).waitFor()
  await page.getByRole("button", { name: "語言" }).waitFor()
  await page.getByRole("button", { name: "管理工作階段" }).waitFor()
  await page.getByText("UniFi Protect 本機 AI Key", { exact: true }).waitFor()
  await page.getByText("等待採用", { exact: true }).first().waitFor()
  if (screenshotDir) {
    await page.screenshot({ path: join(screenshotDir, "settings-zh-TW-1280.png"), fullPage: true })
  }
  await page.getByRole("button", { name: "語言" }).click()
  await page.getByRole("menuitemradio", { name: "English" }).click()
  await page.getByRole("heading", { name: "Settings" }).waitFor()

  // Theme is a separate preference and changing it must preserve the session.
  await page.getByRole("button", { name: "Theme" }).click()
  await page.getByRole("menuitemradio", { name: "Light" }).click()
  await page.waitForFunction(() => !document.documentElement.classList.contains("dark"))
  assert.equal(await page.evaluate(() => localStorage.getItem("keystone-theme")), "light")
  await page.getByRole("button", { name: "Theme" }).click()
  await page.getByRole("menuitemradio", { name: "Dark" }).click()
  await page.waitForFunction(() => document.documentElement.classList.contains("dark"))
  assert.equal(await page.evaluate(() => localStorage.getItem("keystone-theme")), "dark")
  await page.getByRole("button", { name: "Theme" }).click()
  await page.getByRole("menuitemradio", { name: "Light" }).click()
  await page.getByRole("button", { name: "Management session", exact: true }).waitFor()

  const viewportWidths = [1920, 1440, 1280, 1024, 390]
  for (const width of viewportWidths) {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 1080 })
    await page.evaluate(() => new Promise((resolve) => requestAnimationFrame(() => resolve(true))))
    const dimensions = await page.evaluate(() => ({
      document: document.documentElement.scrollWidth,
      viewport: window.innerWidth,
    }))
    assert(dimensions.document <= dimensions.viewport + 1, `${width}px layout overflows: ${JSON.stringify(dimensions)}`)
    assert(await page.getByText("Actual analysis frame:").isVisible())
    if (screenshotDir) {
      await page.screenshot({ path: join(screenshotDir, `settings-${width}.png`), fullPage: true })
    }
  }
  if (screenshotDir) {
    for (const [locale, tab, login, password] of [
      ["en-US", "Camera Settings", "Password Protected", "Management password"],
      ["zh-CN", "摄像头设置", "密码保护", "管理密码"],
      ["zh-TW", "攝影機設定", "密碼保護", "管理密碼"],
    ]) {
      const localized = await browser.newContext({ viewport: { width: 1280, height: 900 } })
      await localized.addInitScript((value) => localStorage.setItem("keystone.dashboard.locale", value), locale)
      const view = await localized.newPage()
      await view.goto(mainOrigin, { waitUntil: "domcontentloaded" })
      await view.getByRole("tab", { name: tab }).click()
      await view.getByRole("button", { name: login, exact: true }).waitFor()
      await view.screenshot({ path: join(screenshotDir, `camera-settings-${locale}.png`), fullPage: true })
      await view.getByRole("button", { name: login, exact: true }).click()
      await view.getByLabel(password).waitFor()
      await view.screenshot({ path: join(screenshotDir, `login-${locale}.png`) })
      await localized.close()
    }
  }
  console.log(`Dashboard Settings auth, profile writes, and ${viewportWidths.join(", ")}px layouts passed using synthetic fixtures.`)
} finally {
  await browser.close()
  attackerServer.closeAllConnections()
  server.closeAllConnections()
  await new Promise((resolve) => attackerServer.close(resolve))
  await new Promise((resolve) => server.close(resolve))
}
