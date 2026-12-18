# Fixed upstream increment

R2 merges upstream `069b8d4c5c7ded883f78bd17e1c81a9ceb275ccf` from
`fdbed5ea91f162c85bdd6f47610430c26a770a9a`. At fetch time this was upstream
main. The increment contains #462 and #465. The merge retains both histories.

## Integration review

- #462 adds shared media extraction, frame-difference and VLM JSON endpoints.
  The app retains the Fork's profile operations, management authentication and
  trusted proxies while wiring the upstream perception service and vision slot.
  The media endpoints use the upstream authorization and origin handling.
- #465 stages dependency wheels before replacing runtime packages, separating
  CPU, OpenVINO and CUDA installations to avoid overlapping ONNX Runtime files.
  Its installer tests remain part of the full suite. This does not qualify a
  real GPU installation.
- The AIO's existing Basic Events settings and fixed profile storage are
  unchanged. Perception container dependencies are updated independently.
  Hardware qualification remains deferred.
- CI installs FFprobe alongside the pinned imageio-ffmpeg executable and
  records executable paths, versions and SHA-256 values. The real-media tests
  check interoperability. Linux and macOS use their distribution's FFprobe,
  whose exact build is recorded for each run.
