import assert from "node:assert/strict"
import { chromium } from "playwright"

const origin = process.env.KEYSTONE_BROWSER_FIXTURE_URL
assert(origin, "fixture URL is required")
const browser = await chromium.launch({
  headless: true,
  ...(process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE
    ? { executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE } : {}),
})
try {
  const context = await browser.newContext({ ignoreHTTPSErrors: true })
  const page = await context.newPage()
  page.setDefaultTimeout(180_000)
  await page.goto(origin, { waitUntil: "domcontentloaded" })
  await page.getByRole("tab", { name: "Camera Settings" }).click()
  await page.getByRole("button", { name: "Password Protected" }).click()
  await page.getByLabel("Management password").fill("synthetic-dashboard-password")
  await page.getByRole("button", { name: "Sign in", exact: true }).click()
  await page.getByRole("button", { name: "Management session", exact: true }).waitFor()

  const deniedWrite = await page.evaluate(async () => (await fetch("/api/analysis/profile", {
    method: "POST", headers: { "Content-Type": "application/json" }, body: "{}",
  })).status)
  assert.equal(deniedWrite, 403, "writes without CSRF must be rejected")
  const anonymous = await browser.newContext({ ignoreHTTPSErrors: true })
  const anonymousPage = await anonymous.newPage()
  await anonymousPage.goto(origin, { waitUntil: "domcontentloaded" })
  const deniedRead = await anonymousPage.evaluate(async () => (await fetch(
    "/api/analysis/profile/operations/0123456789abcdef0123456789abcdef",
  )).status)
  assert.equal(deniedRead, 401, "operation reads require a live management session")
  await anonymous.close()

  const attacker = await context.newPage()
  const otherSite = new URL(origin)
  otherSite.hostname = "localhost"
  // Navigate from a different site so the browser supplies real Fetch Metadata.
  // A top-level navigation avoids CORS hiding the server's response from fetch.
  await attacker.goto(new URL("/healthz", otherSite).toString(), { waitUntil: "domcontentloaded" })
  await attacker.evaluate((target) => {
    const link = document.createElement("a")
    link.href = target + "/api/analysis/profile/operations/0123456789abcdef0123456789abcdef"
    link.textContent = "Open operation"
    document.body.append(link)
  }, origin)
  const crossSiteResponse = attacker.waitForResponse((response) =>
    new URL(response.url()).pathname.startsWith("/api/analysis/profile/operations/"),
  )
  await attacker.getByRole("link", { name: "Open operation" }).click()
  const rejected = await crossSiteResponse
  assert.equal((await rejected.request().allHeaders())["sec-fetch-site"], "cross-site")
  assert.equal(rejected.status(), 403, "cross-site operation reads must be rejected")
  await attacker.close()

  async function apply(selection, mode) {
    const submission = page.waitForResponse((response) =>
      new URL(response.url()).pathname === "/api/analysis/profile" && response.request().method() === "POST",
    )
    const operation = page.waitForResponse((response) =>
      new URL(response.url()).pathname.startsWith("/api/analysis/profile/operations/")
      && response.status() === 200,
    )
    await page.getByLabel("Analysis Profile").selectOption(selection)
    await page.getByRole("button", { name: "Apply settings" }).click()
    const accepted = await submission
    assert.equal(accepted.status(), 202)
    assert((await accepted.request().allHeaders())["x-csrf-token"], "write must carry CSRF token")
    const response = await operation
    const headers = await response.request().allHeaders()
    assert.equal(headers.origin, undefined, "normal same-origin GET must work without Origin")
    assert.equal(headers["sec-fetch-site"], "same-origin")
    await page.waitForFunction(async ({ selection, mode }) => {
      const status = await (await fetch("/api/status", { cache: "no-store" })).json()
      const camera = status.aiport?.pairedCameras?.[0]
      const stream = camera?.analysisStream
      return stream?.mode === mode && (selection === "" || stream.activeProfileToken === selection)
        && stream.analysisGeneration === stream.readerAnalysisGeneration
        && stream.analysisFramesCompleted > 0
    }, { selection, mode }, { timeout: 180_000 })
    const first = await page.evaluate(async () => (await (await fetch("/api/status")).json())
      .aiport.pairedCameras[0].analysisStream.analysisFramesCompleted)
    await page.waitForFunction(async (first) => (await (await fetch("/api/status")).json())
      .aiport.pairedCameras[0].analysisStream.analysisFramesCompleted > first, first, { timeout: 60_000 })
    await page.getByText("Analysis settings updated.", { exact: true }).waitFor()
  }

  await apply("synthetic-minor", "profile")
  await apply("", "follow_protect")
  await apply("synthetic-minor", "profile")
  await apply("", "follow_protect")
  console.log("DASHBOARD_REAL_ANALYZER_SWITCH_CYCLES_OK")
  await context.close()
} finally {
  await browser.close()
}
