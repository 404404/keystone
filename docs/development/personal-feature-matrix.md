# Personal feature matrix

| Feature | Integration decision | Validation |
| --- | --- | --- |
| Fixed analysis profiles and display names | Retain personal persistence and switching | Profile reload, reconnect, name persistence |
| Main recording and substream analysis | Retain independent ownership | No extra stream on profile changes, no stale frames |
| HD snapshots and overlay | Retain opt-in behavior | Timestamp matching, fallback, audio and resource release |
| Dashboard preview and trusted LAN management | Retain access controls | Authentication, origin and proxy boundaries |
| VA-API and OpenVINO | Preserve upstream safety checks and personal defaults | CPU fallback and media lifecycle tests |
| YOLOX output validation and CPU fallback | Retain strict validation and bounded retry | Invalid outputs, concurrency and stale results |
| Native call supervision | Coordinate upstream watchdog with process observer | Exit code, database shutdown and restart history |
| GPU 2 FPS and optional CPU 1 FPS fallback | Retain opt-in policy | Timestamp discontinuities and event lifecycle |
| D-FINE and independent CLIP | Retain existing implementations | Output and fallback regressions |
| OSD OCR | Retain personal implementation | Configuration and worker lifecycle |
| Diagnostic redaction | Retain local safety rules | Synthetic credential tests |
| CPU and Intel preview publishing | Keep personal publishing policy | CI permissions and exact revision checks |
