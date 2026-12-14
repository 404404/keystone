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
      deviceId: "001122AABBCC",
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
        analysisFpsObserved: 1,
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
let profileUpdateCsrf = null
let profileOperationCsrf = null
let profileRefresh = null
let profileRefreshCsrf = null
let defaultsUpdate = null
let defaultsUpdateCsrf = null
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
    response.writeHead(200, { "Content-Type": "application/json" })
    response.end(JSON.stringify({ configured: true, authenticated: false }))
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
    response.writeHead(200, { "Content-Type": "application/json" })
    response.end(JSON.stringify({ authenticated: true, csrfToken: "fixture-csrf-token" }))
    return
  }
  if (url.pathname === "/api/analysis/profile" && request.method === "POST") {
    const chunks = []
    for await (const chunk of request) chunks.push(chunk)
    profileUpdate = JSON.parse(Buffer.concat(chunks).toString("utf8"))
    profileUpdateCsrf = request.headers["x-csrf-token"]
    response.writeHead(202, { "Content-Type": "application/json" })
    response.end(JSON.stringify({ accepted: true, operationId: "fixture-operation-id", status: "queued" }))
    return
  }
  if (url.pathname === "/api/analysis/profile/operations/fixture-operation-id" && request.method === "GET") {
    profileOperationCsrf = request.headers["x-csrf-token"]
    response.writeHead(200, { "Content-Type": "application/json" })
    response.end(JSON.stringify({ status: "succeeded", result: { ok: true, mode: "profile", active: true } }))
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
if (screenshotDir) await mkdir(screenshotDir, { recursive: true })
const browser = await chromium.launch({ headless: true, args: ["--no-sandbox"] })
try {
  const page = await browser.newPage({ viewport: { width: 1280, height: 900 } })
  await page.goto(`http://127.0.0.1:${address.port}/`, { waitUntil: "domcontentloaded" })
  await page.getByRole("heading", { name: "Settings" }).waitFor()
  await page.getByRole("tab", { name: "Camera Settings" }).click()
  await page.getByText("Fixture low profile", { exact: true }).waitFor()
  await page.getByText("Playable", { exact: true }).first().waitFor()
  assert.equal(await page.getByLabel("Analysis Profile").isDisabled(), true)

  await page.getByRole("button", { name: "Sign in to manage" }).click()
  await page.getByLabel("Management password").fill("synthetic-rejected-password")
  await page.getByRole("button", { name: "Sign in", exact: true }).click()
  await page.getByRole("alert").getByText("Sign in failed. Confirm HTTPS access and the management password.").waitFor()
  if (screenshotDir) {
    await page.screenshot({ path: join(screenshotDir, "management-login-error-1280.png"), fullPage: true })
  }
  await page.getByLabel("Management password").fill("synthetic-correct-password")
  await page.getByRole("button", { name: "Sign in", exact: true }).click()
  await page.getByRole("button", { name: "Management session", exact: true }).waitFor()

  const profileRefreshResponse = page.waitForResponse((response) => {
    const request = response.request()
    return new URL(response.url()).pathname === "/api/onvif/profiles/refresh" && request.method() === "POST"
  })
  await page.getByRole("button", { name: "Refresh profiles", exact: true }).click()
  await profileRefreshResponse
  assert.deepEqual(profileRefresh, { deviceId: "001122AABBCC" })
  assert.equal(profileRefreshCsrf, "fixture-csrf-token")
  await page.getByLabel("Analysis Profile").selectOption("fixture-profile-token")
  const profileUpdateResponse = page.waitForResponse((response) => {
    const request = response.request()
    return new URL(response.url()).pathname === "/api/analysis/profile" && request.method() === "POST"
  })
  const profileOperationResponse = page.waitForResponse((response) => {
    const request = response.request()
    return new URL(response.url()).pathname === "/api/analysis/profile/operations/fixture-operation-id"
      && request.method() === "GET"
  })
  await page.getByRole("button", { name: "Apply settings" }).click()
  await profileUpdateResponse
  await profileOperationResponse
  assert.equal(profileUpdate?.profileToken, "fixture-profile-token")
  assert.equal(profileUpdate?.deviceId, "001122AABBCC")
  assert.equal(profileUpdateCsrf, "fixture-csrf-token")
  assert.equal(profileOperationCsrf, "fixture-csrf-token")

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
  await page.getByText("Object detector").waitFor()
  await page.getByRole("tab", { name: "Diagnostics" }).click()
  await page.getByText("Reader generation", { exact: true }).waitFor()
  await page.getByRole("tab", { name: "Camera Settings" }).click()
  await page.getByText("Actual analysis frame:").waitFor()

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
  console.log(`Dashboard Settings auth, profile writes, and ${viewportWidths.join(", ")}px layouts passed using synthetic fixtures.`)
} finally {
  await browser.close()
  await new Promise((resolve) => server.close(resolve))
}
