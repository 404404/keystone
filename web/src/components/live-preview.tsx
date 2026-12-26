import { useEffect, useRef, useState } from "react"
import { Scan, X } from "lucide-react"
import { Button } from "@/components/ui/button"
import { useI18n } from "@/lib/i18n"

type PreviewBox = [string, [number, number, number, number]]

async function play(id: string, canvas: HTMLCanvasElement, signal: AbortSignal) {
  const response = await fetch("api/live/" + encodeURIComponent(id), { signal, cache: "no-store", headers: { "X-Keystone-Read": "1" } })
  if (!response.ok || !response.body) throw new Error("Live preview unavailable")
  const context = canvas.getContext("2d")
  if (!context) throw new Error("Live preview unavailable")
  const reader = response.body.getReader()
  let chunk = new Uint8Array(0)
  async function read(size: number) {
    const result = new Uint8Array(size)
    let offset = 0
    while (offset < size) {
      if (!chunk.length) {
        const next = await reader.read()
        if (next.done) throw new Error("Live preview unavailable")
        chunk = new Uint8Array(next.value)
      }
      const count = Math.min(size - offset, chunk.length)
      result.set(chunk.subarray(0, count), offset)
      offset += count
      chunk = chunk.subarray(count)
    }
    return result
  }
  try {
    while (!signal.aborted) {
      const size = new DataView((await read(4)).buffer).getUint32(0)
      if (!size || size > 16 * 1024 * 1024) throw new Error("Live preview unavailable")
      const packet = await read(size)
      const split = packet.indexOf(10)
      if (split < 0) throw new Error("Live preview unavailable")
      const boxes = JSON.parse(new TextDecoder().decode(packet.subarray(0, split))) as PreviewBox[]
      const image = await createImageBitmap(new Blob([packet.subarray(split + 1)], { type: "image/jpeg" }))
      const { width, height } = image
      if (canvas.width !== width || canvas.height !== height) {
        canvas.width = width
        canvas.height = height
      }
      context.drawImage(image, 0, 0)
      image.close()
      if (canvas.dataset.boxes === "on") {
        context.lineWidth = Math.max(2, width / 420)
        for (const [kind, [x, y, right, bottom]] of boxes) {
          context.strokeStyle = kind === "person" ? "#00ff80" : kind === "vehicle" ? "#ffcc00" : "#63b3ff"
          context.strokeRect(x * width, y * height, (right - x) * width, (bottom - y) * height)
        }
      }
      canvas.hidden = false
    }
  } finally {
    await reader.cancel().catch(() => {})
  }
}

export function LivePreview({ id, name, close }: { id: string; name: string; close: () => void }) {
  const canvas = useRef<HTMLCanvasElement>(null)
  const [boxes, setBoxes] = useState(true)
  const [failed, setFailed] = useState(false)
  const { t } = useI18n()
  useEffect(() => {
    const controller = new AbortController()
    play(id, canvas.current!, controller.signal).catch(() => {
      if (!controller.signal.aborted) setFailed(true)
    })
    return () => controller.abort()
  }, [id])
  return (
    <div className="mt-3 rounded-md border">
      <div className="flex items-center gap-2 p-2">
        <strong className="mr-auto truncate text-sm">{name}</strong>
        <Button size="sm" variant={boxes ? "secondary" : "ghost"} aria-pressed={boxes} onClick={() => setBoxes(!boxes)}>
          <Scan /> {t("Detection boxes")}
        </Button>
        <Button size="icon" variant="ghost" aria-label={t("Close preview")} onClick={close}><X /></Button>
      </div>
      {failed && <p role="alert" className="p-2 text-sm">{t("Live preview unavailable")}</p>}
      <canvas ref={canvas} hidden={failed} data-boxes={boxes ? "on" : "off"}
        aria-label={t("Live preview")} className="max-h-[65vh] max-w-full bg-black" />
    </div>
  )
}
