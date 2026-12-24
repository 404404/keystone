import { useEffect, useRef, useState } from "react"
import { Scan, X } from "lucide-react"
import { Button } from "@/components/ui/button"

async function play(camera: string, canvas: HTMLCanvasElement, signal: AbortSignal) {
  const response = await fetch(`api/live/${encodeURIComponent(camera)}`, {
    headers: { "X-Keystone-Preview": "1" }, signal, cache: "no-store",
  })
  if (response.status === 403) throw new Error("Live video requires local access or a dashboard allowlist.")
  if (!response.ok || !response.body) throw new Error("Live preview unavailable.")
  const context = canvas.getContext("2d")!
  const reader = response.body.getReader()
  let chunk = new Uint8Array(0)
  async function read(size: number) {
    const result = new Uint8Array(size)
    let offset = 0
    while (offset < size) {
      if (!chunk.length) {
        const next = await reader.read()
        if (next.done) throw new Error("Camera stream ended.")
        chunk = new Uint8Array(next.value)
      }
      const count = Math.min(size - offset, chunk.length)
      result.set(chunk.subarray(0, count), offset)
      offset += count
      chunk = chunk.subarray(count)
    }
    return result
  }
  const decoder = new TextDecoder()
  while (!signal.aborted) {
    const size = new DataView((await read(4)).buffer).getUint32(0)
    if (!size || size > 16 * 1024 * 1024) throw new Error("Invalid preview frame.")
    const frame = await read(size)
    const split = frame.indexOf(10)
    const boxes: number[][] = JSON.parse(decoder.decode(frame.subarray(0, split)))
    const image = await createImageBitmap(new Blob([frame.subarray(split + 1)], { type: "image/jpeg" }))
    const { width, height } = image
    if (canvas.width !== width || canvas.height !== height) {
      canvas.width = width
      canvas.height = height
    }
    context.drawImage(image, 0, 0)
    image.close()
    if (canvas.dataset.boxes !== "off") {
      context.lineWidth = Math.max(3, width / 420)
      context.strokeStyle = "#00ff80"
      for (const [x, y, right, bottom] of boxes) {
        context.strokeRect(x * width, y * height, (right - x) * width, (bottom - y) * height)
      }
    }
    canvas.hidden = false
  }
}

export function LivePreview({ id, name, close }: { id: string; name: string; close: () => void }) {
  const canvas = useRef<HTMLCanvasElement>(null)
  const [boxes, setBoxes] = useState(true)
  const [error, setError] = useState("")
  useEffect(() => {
    const controller = new AbortController()
    play(id, canvas.current!, controller.signal).catch((reason) => {
      if (!controller.signal.aborted) setError(reason.message || "Preview interrupted.")
      controller.abort()
    })
    return () => controller.abort()
  }, [id])
  return (
    <div className="border-b">
      <div className="flex items-center gap-2 p-2 pl-4">
        <strong className="mr-auto truncate text-sm">{name}</strong>
        <Button size="sm" variant={boxes ? "secondary" : "ghost"} aria-pressed={boxes} onClick={() => setBoxes(!boxes)}>
          <Scan /> Boxes
        </Button>
        <Button size="icon" variant="ghost" aria-label="Close preview" onClick={close}><X /></Button>
      </div>
      {error ? <p role="alert" className="p-4 text-sm">{error}</p> : (
        <div className="relative grid min-h-40 place-items-center bg-black text-sm text-white">
          <span className="absolute">Connecting…</span>
          <canvas ref={canvas} hidden data-boxes={boxes ? "on" : "off"} aria-label={`Live video from ${name}`}
            className="relative max-h-[65vh] max-w-full" />
        </div>
      )}
    </div>
  )
}
