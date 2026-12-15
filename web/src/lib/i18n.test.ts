import { describe, expect, it } from "vitest"

import { dashboardErrorText, safeDashboardErrorCode, translateMessage } from "./i18n"

describe("Dashboard locale messages", () => {
  it("translates supported UI copy and interpolates dynamic numbers", () => {
    expect(translateMessage("zh-CN", "Services")).toBe("服务")
    expect(translateMessage("zh-CN", "Refreshing every {seconds}s · click to pause", { seconds: 15 }))
      .toBe("每 15 秒刷新 · 点击暂停")
  })

  it("keeps English fallback and device supplied text unchanged", () => {
    expect(translateMessage("zh-CN", "Camera EXAMPLE_01")).toBe("Camera EXAMPLE_01")
    expect(translateMessage("zh-TW", "未列入字典的 Profile 原名")).toBe("未列入字典的 Profile 原名")
  })

  it("provides distinct Traditional Chinese wording for the main navigation", () => {
    expect(translateMessage("zh-TW", "Services")).toBe("服務")
    expect(translateMessage("zh-TW", "Settings")).toBe("設定")
    expect(translateMessage("zh-TW", "Login")).toBe("登入")
  })

  it("localizes overview, activity and model labels without changing model names", () => {
    expect(translateMessage("zh-CN", "Local AI Key for UniFi Protect")).toBe("UniFi Protect 本地 AI Key")
    expect(translateMessage("zh-CN", "Pending adoption")).toBe("等待采用")
    expect(translateMessage("zh-CN", "D-FINE packages")).toBe("D-FINE 包裹检测")
    expect(translateMessage("zh-TW", "D-FINE packages")).toBe("D-FINE 套件")
    expect(translateMessage("zh-TW", "Faces")).toBe("人臉")
    expect(translateMessage("en-US", "Pending adoption")).toBe("Pending adoption")
  })

  it("localizes service copy and structured diagnostic labels", () => {
    expect(translateMessage("zh-CN", "Keystone presents itself to UniFi Protect as an AI Key over the UCP4 control channel."))
      .toContain("UCP4")
    expect(translateMessage("zh-TW", "Keystone presents itself to UniFi Protect as an AI Key over the UCP4 control channel."))
      .toContain("UCP4")
    expect(translateMessage("zh-TW", "Reader Generation")).toBe("讀取器世代")
    expect(translateMessage("zh-TW", "Consumer completion FPS")).toBe("消費者完成 FPS")
    expect(translateMessage("zh-CN", "Yes")).toBe("是")
  })

  it("shows a localized safe explanation with its stable error code", () => {
    const t = (message: string) => translateMessage("zh-CN", message)
    expect(safeDashboardErrorCode("candidate_activation_failed")).toBe("candidate_activation_failed")
    expect(dashboardErrorText(t, "candidate_activation_failed"))
      .toBe("无法启用所选码流，已恢复之前的码流。 (candidate_activation_failed)")
    expect(dashboardErrorText(t, "reader_disconnected"))
      .toBe("读取器在输出帧前结束。 (reader_disconnected)")
    expect(safeDashboardErrorCode("rtsp://example.invalid/live")).toBe("request_failed")
    expect(dashboardErrorText(t, "request_failed")).toBe("请求失败。")
  })

  it("localizes dynamic service health and elapsed-time messages", () => {
    expect(translateMessage("zh-CN", "3 of 8 services healthy")).toBe("3 / 8 项服务正常")
    expect(translateMessage("zh-CN", "Virtual AI Port is failing")).toBe("虚拟 AI Port 故障")
    expect(translateMessage("zh-TW", "Protect connected 12m ago")).toBe("Protect 已連線 12 分鐘前")
    expect(translateMessage("zh-CN", "analysis consumer stale")).toBe("分析消费者状态已过期")
    expect(translateMessage("zh-TW", "ffmpeg_stdout_wait_timeout")).toBe("等待 FFmpeg 標準輸出逾時")
    expect(translateMessage("zh-CN", "3.5s")).toBe("3.5 秒")
    expect(translateMessage("zh-TW", "24 bytes")).toBe("24 位元組")
  })
})
