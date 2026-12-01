# Keystone

**Local AI Key and AI Port for UniFi Protect — on hardware you already own.**

UniFi Protect's best AI features — searching footage with plain English, getting detailed event descriptions, and adding smart detections to third-party cameras — normally require Ubiquiti's AI Key and AI Port hardware. **Keystone** brings those same native features to Protect using open, local models on your own server.

It adopts directly inside **UniFi Protect → Devices** just like real Ubiquiti hardware. No database hacks, no patched Protect files, and no cloud subscriptions.

> Unofficial community project; not affiliated with or endorsed by Ubiquiti Inc. No vendor firmware, proprietary binaries, or vendor model weights are included. Tested on **UniFi Protect 7.3.74**.

![UniFi Protect showing Keystone adopted as AI Key and AI Port with 7 paired ONVIF cameras](docs/images/protect-devices.png)

## What you get

- **Search your footage in plain English (Find Anything)**
  Type *"red Tesla today"* or *"person with a backpack last hour"* — or upload a reference photo — right inside Protect's native search bar. Keystone indexes detected people, vehicles, and animals locally so you find clips in seconds instead of scrubbing timelines.

- **Event descriptions that tell you what actually happened**
  Turn vague *"Vehicle detected"* notifications into concrete summaries like *"White sedan driving past on the right side of the driveway"* or *"UPS delivery driver carrying a cardboard box to the front porch."* Keystone looks across 3 moments of each clip so a car driving past isn't mislabeled as parked, supports optional per-camera layout hints (so it knows which way is entering vs. exiting), shares short-term CLIP-verified context across cameras as subjects move around your property, and supports one-click on-demand summaries on any event.

- **Native smart detections on third-party ONVIF cameras (built-in AI Port)**
  Already bringing Nest, Reolink, Amcrest, or other ONVIF/RTSP cameras into Protect? Pair up to **10 HD cameras** to Keystone's built-in virtual AI Port to unlock native person, vehicle, and animal detections, custom detection and exclude zones, and AI captions — without buying a separate AI Port for every camera or two.

- **Works with Protect's native filters and alarms**
  Every description automatically maps onto Protect's built-in tag vocabulary (`tesla`, `ups`, `dog`, `backpack`, `red`, …), so Protect's UI filters and Alarm Manager triggers work out of the box.

- **Private by default, flexible when you want it**
  Everything can stay 100% on your LAN using **Ollama**, **CLIP**, and **YOLOX** — or you can point the vision step at any OpenAI-compatible or Anthropic endpoint. Includes a local status dashboard and optional webhooks/MQTT if you also want rich captions sent to Home Assistant or ntfy.

![Keystone local status dashboard](docs/images/dashboard.png)

## Quick start (Docker Compose)

The included [docker-compose.yml](docker-compose.yml) sets up both Keystone and the local `pgvector` database that UniFi Protect 7.3+ uses for Find Anything search:

```bash
cp config.example.yaml config.yaml
# Edit controller.host and vision.base_url / vision.model
# Optional: set KEYSTONE_PG_ADMIN_PASSWORD in .env
docker compose up -d --build
```

Then open **UniFi Protect → UniFi Devices** and adopt the discovered **AI Key**. Initial credentials default to `ubnt` / `ubnt` and are rotated automatically by Protect on adoption.

> **Why host networking?** Both containers use `network_mode: host` so Protect can discover Keystone on your LAN and connect directly on the ports it expects, while PostgreSQL restricts its admin account to `127.0.0.1` only.

## Quick start (Python 3.12+ / LXC / systemd)

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

keystone init --controller 192.168.1.1 --ollama http://192.0.2.20:11434 --model qwen3.5:9b
keystone trust -c config.yaml --pin
keystone run -c config.yaml
```

If you run without Docker Compose and want Find Anything search on Protect 7.3+, install PostgreSQL 16+ with `pgvector`, enable TLS (`ssl = on`), run [docker/init-protect-db.sql](docker/init-protect-db.sql), and set `device.sync_postgres_password: true` in `config.yaml`.

## Adding third-party ONVIF cameras (built-in AI Port)

To enable the built-in virtual AI Port, turn it on in `config.yaml`:

```yaml
aiport:
  enabled: true
  mgmt_port: 443              # Requires root or CAP_NET_BIND_SERVICE
  detector_variant: yolox_m   # yolox_tiny (416px) | yolox_s / yolox_m / yolox_l (640px)
  detector_threads: 2
  detect_fps: 1.0
  confidence_threshold: 0.45
```

Restart Keystone, adopt the discovered **AI Port** in **UniFi Protect → UniFi Devices**, pair your ONVIF cameras to it, and enable **Basic Object Recognition** + **AI Summary** under **Protect → Settings → Intelligence**.

## Hardware & sizing

- **Keystone host (CPU-only)**: ~3.5–4.5 GiB RAM for CLIP ViT-L/14 + `yolox_m` across 7x 1080p ONVIF cameras (~6% steady-state CPU on an Intel Core Ultra 5 with motion gating at `1.0 fps`, `detector_threads: 2`).
- **Vision model (Ollama or API)**: Can run on the same machine or on a separate GPU/iGPU box (`vision.base_url`). With `qwen3.5:9b` at 3 frames (`960px`), warm captions take ~24s on an iGPU/NPU host or ~2–5s on a discrete GPU. Set `vision.max_image_side: 640` for ~35–40% faster prompt evaluation.

---

## Under the hood (Technical details)

### Architecture & protocol compatibility

- **AI Key (`UP-AI-KEY`, `0xa5f0`)**: Advertises via Ubiquiti UDP `10001` discovery, serves `/api/info`, `/api/adopt`, and `/api/readopt` over HTTPS (`:8080`), authenticates to Protect via mTLS with pinned controller SHA-256 certificates, handles UCP4 control commands (`:7442`), and syncs rotated passwords to PostgreSQL (`unifi-protect` role) for Protect 7.3+ `isSearchHost` vector search.
- **Vision pipeline**: Samples 3 chronological frames (`±1.0s` around each event's `keyMoment`, widened to `±2.0s` on clips `≥ 15s`, at `960px`) for motion-aware VLM captions and maps outputs plus class-filtered attributes onto Protect's 5,375-tag `ramTags` vocabulary. Optionally injects per-camera spatial hints (`cameras:` in `config.yaml`) and short-term CLIP-verified cross-camera sightings (`vision.cross_camera_context_seconds`, default `90s`, min similarity `0.65`) so distant angles benefit from closer cameras. Interactive on-demand summaries (`RequestAI` → `:7968/on_demand_inference`) narrow long exports to a 4-second window and run a fast 1-frame `640px` pass to stay inside Protect's UI timeout.
- **Find Anything (`:7443`)**: Runs local **CLIP ViT-L/14** (768-dim ONNX) for object crop indexing, `NL_PARSE` text queries (with relative time-window parsing), `IMAGE_SEARCH`, and optional CLIP reverification.
- **Built-in AI Port (`UP AI PORT X`, `0xa5f5`)**: Uses Protect's higher-capacity `0xa5f5` profile (`3.0` capacity points, vs. `1.0` on a standard `UP-AI-Port`) so a single Keystone instance can pair up to **10x 1080p ONVIF cameras** (in Protect's UI it appears as `UP AI PORT X`). Relays video to Protect's `ms` (`:7550`/`:7551`) using zero-video-transcode `extendedFlv` with AVC sequence-header normalization and automatic silent-audio fallback, runs motion-gated Apache-2.0 **YOLOX** ONNX detection, and evaluates Protect's configured polygon `zones` and `excludeZones`.

### Security defaults

- **Dashboard**: Binds to `127.0.0.1:8088` by default so captions and metadata are not exposed unauthenticated on the LAN. Set `web.bind_host: 0.0.0.0` (or `KEYSTONE_WEB_BIND_HOST`) only on a trusted management network or behind an authenticating reverse proxy.
- **TLS pinning**: Controller control/media (`:7442`/`:7444`), search (`:7443`), and encrypted FLV relays enforce exact leaf SHA-256 pins (TOFU by default, or pre-verified via `keystone trust --pin --control-fingerprint ...`).
- **Enrollment credentials**: Setting a custom `device.password` or `aiport.password` disables factory `ubnt`/`ui` fallbacks. Once adopted, Protect rotates credentials automatically.

### Required network ports (for segmented VLANs)

| Direction | Port | Purpose |
| --- | --- | --- |
| Keystone → Protect | `TCP 7442` | UCP4 control WebSocket (`ds`) & AI Port avclient WSS |
| Keystone → Protect | `TCP 7443` | Find Anything NL Search WebSocket |
| Keystone → Protect | `TCP 7444` | Media export downloads & RAM callbacks |
| Keystone → Protect | `TCP 7550` / `7551` | AI Port `extendedFlv` video ingest (`ms`, when AI Port enabled) |
| Protect → Keystone | `TCP 8080` | AI Key adoption management HTTPS (`/api/info`, `/api/adopt`, `/api/readopt`) |
| Protect → Keystone | `TCP 443` | AI Port adoption management HTTPS (`/api/1.2/login`, `/api/1.2/manage`, when AI Port enabled) |
| Protect → Keystone | `TCP 5432` | PostgreSQL + `pgvector` over TLS for Protect 7.3+ Find Anything (`isSearchHost`) |
| Protect ↔ Keystone | `UDP 10001` | Ubiquiti v1 LAN discovery (optional if adopted by IP) |

### Development

```bash
ruff check src tests
pytest -v
```

## License & Acknowledgments

Licensed under the **Apache License 2.0** (see [LICENSE](LICENSE) and [NOTICE](NOTICE)).

- Interoperability observations for Protect's UCP4 AI Key wire protocol reference public Apache-2.0 documentation from [Olli0103/unifi-protect-local-ai](https://github.com/Olli0103/unifi-protect-local-ai).
- Find Anything embeddings use MIT-licensed OpenAI CLIP ViT-L/14 ONNX weights via [Xenova/clip-vit-large-patch14](https://huggingface.co/Xenova/clip-vit-large-patch14) (downloaded at runtime).
- Optional ONVIF object detection uses Apache-2.0 [YOLOX](https://github.com/Megvii-BaseDetection/YOLOX) ONNX weights (downloaded at runtime).

---

Built by [Colin Armstrong](https://armstr.ng)
