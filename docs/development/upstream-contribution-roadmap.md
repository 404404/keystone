# Upstream contribution roadmap

1. Propose YOLOX runtime output validation and bounded CPU fallback as a focused change using the existing guarded session. Include synthetic failures, concurrency, and stale-result tests.
2. Discuss independent native-call supervision and CPU fallback timeout coverage with upstream maintainers. Coordinate a single restart authority and preserve database shutdown.
3. Evaluate opt-in FPS fallback separately. Keep CPU-only defaults unchanged and test clock discontinuities and event semantics.
4. Track open stream and clock work before adapting fixed profiles or relay ownership. Do not cherry-pick unmerged contributions without a separate decision.
5. Keep deployment-specific management and publishing policy in the personal fork. Split other portable features into small proposals with independent tests.

This roadmap does not authorize remote changes or publication.
