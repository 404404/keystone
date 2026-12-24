# R2.2 integration review

Base: `b22ca0fa8e14dcc37d2bd74f8b579e5a1d3e9af9`. Contribution: [#3](https://github.com/404404/keystone/pull/3), `6835ef7726e8d3cfe807c170be81e5730add060f` by kirito718. The integration merge retains the contribution as a parent. The runtime implementation is adapted to the R2.1 route and generation rules.

| Contribution | Decision | Reason |
| --- | --- | --- |
| Automatic detection stream selection | Do not adopt | Explicit saved Profile intent and the existing route resolver take precedence. |
| Relay reuse | Adapt | Subscribe to the existing paired relay; do not create an additional camera connection. |
| GOP cache | Adapt | Retain at most one previous GOP in addition to the current bounded GOP when HD snapshots are enabled. |
| HD snapshots | Adapt | Best effort, estimated clock match and bounded background work; retain the analysis image on failure. |
| Live preview | Adapt | Authenticated, on demand, shared decoder and one bounded queue per viewer. |
| Box interpolation | Adapt | Match track IDs only within the same generation and a bounded time window. |
| Protect video2 overlay | Adapt | Experimental and disabled by default; separate local encoder and clean video2 fallback. Video1 is not replaced. |
| Audio retry and relay lifecycle | Retain R2.1 | Keep the existing retry, recording and audio handling. Overlay has no audio. |
| Dashboard and access control | Adapt | Use existing management sessions, translations and embedded bundle. |

The contribution remains open for its author. After review, prefer merging the complete feature branch with a merge commit to retain ancestry. Do not merge the original PR independently over the adapted implementation.

## OSD limitations

Local Tesseract reads configured text regions in shadow mode. It does not create physical plate boxes or send plate results to Protect. The paired recording stream may itself be a substream. A region hint resolves overlapping Hong Kong and Macau formats only when the operator knows the region. Confirmations require distinct sampled images; unchanged OSD frames do not count as independent samples. Results are bounded in memory and readable only through a management session.

## Remaining field qualification

Real camera timing, video2 interoperability, snapshot match accuracy, OSD freshness and the effect of enabling multiple features require isolated field tests. No real Protect reception or recording qualification is inferred from synthetic media tests.
