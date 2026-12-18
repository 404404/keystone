# R2 Preview readiness

## Scope and source

The R2 integration includes R1 runtime `07e626722728f88e26b17e727926390c8242e048`
as an ancestor and upstream `fdbed5ea91f162c85bdd6f47610430c26a770a9a`.
R1 release preparation `c50a13ce562ad2039965aefdf589093c496ee771` is a
separate line. The Fork's release workflows, strict macOS and read-only
Homebrew qualification, fork image namespace, and release verification remain
in place. The formula source points to the Fork. The upstream docs deployment
step is restricted to the upstream repository.

The exact R2 branch is explicitly listed in the three V2 push workflows and
Publisher. The Publisher verifies repository, workflow IDs, branch, exact SHA,
required jobs and baseline artifacts. For R2 it protects and publishes both
`sha-<SHA>` and `preview-<SHA>` after runtime verification, without moving
the existing floating Preview tag. Formal release gates remain separate.

## Offline migration rehearsal

An isolated copy of the running Preview's identity, certificate, key and
profile files was exercised with network disabled. R1 used its installed
image, R2 used the integrated source with the local test image. No live state
was mounted into either test container. The R1 read, R2 write and R1 reread
preserved the identity, certificate, key and two fixed profile bindings,
including saved media and view metadata. The real profile preparation
requires revalidation before activation. No Protect connection was made.

The test uses `migration-rehearsal.py`. Its checkpoint and input must remain
private. The test does not establish a successful live pairing or exercise
the full AIO startup and database restore.

## Identity and rollback risks

Both versions persist `device-state.json` and reuse a matching device
certificate and key. R2 can replace an unadopted non-Ubiquiti MAC. A changed
explicitly configured MAC can clear adoption state. Preserve the original
state, certificate, key, configured MAC and advertised address. Never run
two instances with the same identity on the live network.

Both versions read profile format versions 1 and 2. R2 revalidates saved
bindings before using them. Preserve the full state backup for rollback,
since an older writer may discard newer fields. A failed revalidation must
not be treated as successful activation.

The bundled PostgreSQL major is 17 in the Dockerfile. The sampled data
directory also reports 17. R2 adds a separate animal-reidentification SQLite
store when that feature is used. Database contents and a full PostgreSQL
restore were not exercised by this file-level rehearsal. Verify the actual
published image's PostgreSQL major and rehearse a complete stopped-state
backup restore before a field upgrade. Never downgrade by changing only the
image against potentially modified state.

## Basic Events Only

The same copied configuration and allowlisted runtime overrides were loaded
by both versions. Both resolved YOLOX Tiny, one detector thread, 1 FPS, width
640 and snapshot width zero. Package, native LPR, faces, animal CLIP and audio
AI were disabled. R2 animal reidentification and shadow were disabled and
motion crops were zero. Check saved per-camera and global overrides and
Protect-enabled categories again at the actual upgrade. The audit script
prints only allowlisted settings and aggregate override counts.

## Qualification and field decision

CPU offline qualification passed. Real VA-API hardware qualification is
**DEFERRED**. Software fallback fault-injection coverage remains in the suite.
Remote exact-SHA qualification and the actual published image are required
before a CPU field trial. Protect event reception, recording continuity and
live profile revalidation remain field checks. No field deployment is
authorized by this report.

## Future CPU field procedure

1. Verify the immutable AMD64 manifest digest, image revision and PostgreSQL
   major. Keep the R1 image locally and record the current Compose project,
   mount sources, resource limits, network identity and configuration.
2. Obtain explicit field-upgrade authorization. Stop only the isolated
   Preview, then archive the complete data directory and all Compose,
   environment and configuration files with restrictive permissions. Hash
   the archive and verify a restore into a separate directory.
3. Change only the Preview image to the verified platform digest. Validate
   Compose without printing secret values. Start only the Preview and check
   identity, saved profiles, actual reader input, consumer progress, Basic
   Events settings and recording relay. Do not re-adopt or alter Protect.
4. For rollback, stop only the Preview, retain the failed state separately,
   restore the complete stopped-state backup and original Compose, verify
   checksums, then start the original pinned image. Verify identity, profile
   and recording state. Keep production untouched.
