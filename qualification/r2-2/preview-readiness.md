# R2.2 Preview readiness

## Configuration and compatibility

The saved analysis Profile, route resolver, generation checks, bounded reader queues and existing recording and audio paths remain authoritative. The new features do not select a camera stream. Live preview requires an authenticated management session and starts on demand. HD snapshots, video2 overlay and OSD OCR default to off; camera settings may override the file defaults. OCR requires local language packs and configured text regions. OCR results remain in shadow mode and are never sent to Protect.

HD matching uses estimated arrival-clock anchors and only the existing paired relay. It cannot obtain a higher resolution than that relay provides. A failed match retains the analysis snapshot. Video2 overlays may lack audio; selecting video2 for recording can record the boxes. Video1 and its audio remain on the existing route. See the [configuration example](../../docs/content/docs/reference/configuration/aiport.mdx).

## Isolated deployment and rollback plan

Deployment is not authorized in this phase. Before any future isolated deployment, record the exact running image digest, configuration, device identities, certificate and state paths, and take a consistent backup with checksums. Preserve the original state separately from a writable candidate copy. Verify the candidate digest and revision and keep all optional features disabled initially. Do not run two instances with the same Protect identity.

After a separately authorized rollout, verify both recording routes, saved analysis Profiles, Reader and Consumer progress, event delivery and resource use. Test preview, snapshots, overlay and OCR independently with synthetic data before enabling any in a field trial. If identity, routing or recording changes unexpectedly, stop the candidate and restore the original image and matching state together; never point the old image at a migrated state without checking compatibility.

The RS820+ field trial, real Protect video2 interoperability, real camera OSD accuracy, and sustained resource measurements remain pending. Synthetic media and local OCR do not qualify those field behaviors.
