import assert from "node:assert/strict"
import { createServer } from "node:http"
import { readFile } from "node:fs/promises"
import { chromium } from "playwright"

const bundlePath = new URL("../src/keystone/ui/index.html", import.meta.url)
const initialHtml = await readFile(bundlePath, "utf8")
const screenshotPath = process.env.DASHBOARD_SCREENSHOT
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
    response.writeHead(200, { "Content-Type": "application/json" })
    response.end(JSON.stringify({ authenticated: true, csrfToken: "fixture-csrf-token" }))
    return
  }
  if (url.pathname === "/api/analysis/profile" && request.method === "POST") {
    const chunks = []
    for await (const chunk of request) chunks.push(chunk)
    profileUpdate = JSON.parse(Buffer.concat(chunks).toString("utf8"))
    profileUpdateCsrf = request.headers["x-csrf-token"]
    response.writeHead(200, { "Content-Type": "application/json" })
    response.end(JSON.stringify({ ok: true, mode: "profile", status: "starting" }))
    return
  }
  if (url.pathname === "/api/onvif/profiles/refresh" && request.method === "POST") {
    response.writeHead(200, { "Content-Type": "application/json" })
    response.end(JSON.stringify({ ok: true }))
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
const browser = await chromium.launch({ headless: true, args: ["--no-sandbox"] })
try {
  const page = await browser.newPage({ viewport: { width: 1280, height: 900 } })
  await page.goto(`http://127.0.0.1:${address.port}/`, { waitUntil: "domcontentloaded" })
  await page.getByRole("heading", { name: "Settings" }).waitFor()
  await page.getByRole("tab", { name: "Camera Settings" }).click()
  await page.getByText("Fixture low profile", { exact: true }).waitFor()
  await page.getByText("Playable", { exact: true }).first().waitFor()

  await page.getByRole("button", { name: "Sign in to manage" }).click()
  await page.getByLabel("Management password").fill("fixture-only-password")
  await page.getByRole("button", { name: "Sign in", exact: true }).click()
  await page.getByRole("button", { name: "Management session", exact: true }).waitFor()
  await page.getByLabel("Analysis Profile").selectOption("fixture-profile-token")
  const profileUpdateResponse = page.waitForResponse((response) => {
    const request = response.request()
    return new URL(response.url()).pathname === "/api/analysis/profile" && request.method() === "POST"
  })
  await page.getByRole("button", { name: "Apply settings" }).click()
  await profileUpdateResponse
  assert.equal(profileUpdate?.profileToken, "fixture-profile-token")
  assert.equal(profileUpdate?.deviceId, "001122AABBCC")
  assert.equal(profileUpdateCsrf, "fixture-csrf-token")

  await page.getByRole("tab", { name: "Global Defaults" }).click()
  await page.getByText("Global analysis defaults").waitFor()
  await page.getByRole("tab", { name: "Models / Runtime" }).click()
  await page.getByText("Object detector").waitFor()
  await page.getByRole("tab", { name: "Diagnostics" }).click()
  await page.getByText("Reader generation").waitFor()
  await page.getByRole("tab", { name: "Camera Settings" }).click()
  await page.getByText("Actual analysis frame:").waitFor()

  await page.setViewportSize({ width: 390, height: 844 })
  await page.waitForTimeout(150)
  const widths = await page.evaluate(() => ({
    document: document.documentElement.scrollWidth,
    viewport: window.innerWidth,
  }))
  assert(widths.document <= widths.viewport + 1, `mobile layout overflows: ${JSON.stringify(widths)}`)
  assert(await page.getByText("Actual analysis frame:").isVisible())
  if (screenshotPath) await page.screenshot({ path: screenshotPath, fullPage: true })
  console.log("Dashboard desktop interaction and 390px mobile layout passed using a synthetic fixture.")
} finally {
  await browser.close()
  await new Promise((resolve) => server.close(resolve))
}
