# R2.2 qualification

## Scope

The candidate retains PR #3 as a Git ancestor. All field deployments and Protect
configuration changes are outside this qualification. See the integration and
rollback notes for feature boundaries.

## Local checks

The initial integration candidate passed the checks below. Final follow-up
changes added configurable preview/overlay rates, runtime status, bounded
snapshot upload coordination and hybrid OCR triggers. See
[final checks](final-checks.md) for the final candidate's results.

- Python: 5,520 passed, 12 skipped; full suite in a network-isolated container.
  The original audio regression cases passed on the unmodified baseline (6 cases)
  and in the candidate suite. The full container lacked local Tesseract; all
  9 OSD tests passed separately with Tesseract, English and Chinese language data
  and Noto CJK installed. Synthetic OCR is not a real-camera accuracy test.
- Ruff and Python compilation passed. Dashboard typecheck, 91 unit tests and
  production build passed; the embedded bundle is included. Oxlint passed with
  3 warnings and 0 errors under a compatible emulated CPU. The native binary
  cannot run on this host's older instruction set. Documentation checks passed.
- Real FFmpeg tests cover bounded preview sharing and release, GOP handling and
  extended-FLV loopback. These are local fixtures, not Protect acceptance.
- A Chromium browser ran four real Analyzer profile switch cycles with an
  isolated loopback fixture. Login, CSRF, cross-site denial and anonymous
  operation reads passed. The first attempt used a tool image without the
  hardened FFmpeg manifest and was rejected at preflight; the successful run
  used a verified media-tool image with no network or field state mounted.

## Offline basic-mode comparison

Three alternating runs per revision used the same synthetic 640x360 H.264
video, one-thread YOLOX Tiny model, 1 FPS cap and no advanced features. Each
formal interval contained 12 sampled frames and 12 actual inferences after a
2-second media warmup. Median total Python CPU seconds were 13.057 (base) and
13.058 (R2.2); FFmpeg CPU seconds 0.453 and 0.452; peak Python RSS 169.61 and
169.60 MiB. Total CPU includes warmup. Median wall time was 15.046 and 15.239
seconds. This short component replay does not qualify live dual-camera load,
advanced features or sustained resource use.
