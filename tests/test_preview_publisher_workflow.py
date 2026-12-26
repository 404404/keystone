import ast
import inspect
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_real_media_fixtures_use_supported_stream_control_arguments():
    from keystone.aiport import AiPortService

    signature = inspect.signature(AiPortService._handle_onvif_stream_control)
    for filename in ("rtsp_safety_smoke.py", "profile_browser_fixture.py"):
        tree = ast.parse((ROOT / "scripts" / filename).read_text())
        calls = [
            node for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "_handle_onvif_stream_control"
        ]
        assert calls, filename
        for call in calls:
            assert all(keyword.arg is not None for keyword in call.keywords)
            signature.bind(None, {}, **{keyword.arg: True for keyword in call.keywords})


def test_preview_publisher_fails_closed_when_immutable_tag_check_is_unavailable():
    workflow = (ROOT / ".github/workflows/preview-publisher.yml").read_text()
    check = workflow.split("- name: Refuse to replace an immutable SHA image tag", 1)[1]
    check = check.split("- name: Build and push the immutable linux/amd64 image", 1)[0]

    assert "https://api.github.com/users/404404/packages/container/keystone/versions" in check
    assert 'parsed_url.path != "/users/404404/packages/container/keystone/versions"' in check
    assert 'exc.code == 404' in check
    assert 'raise\n' in check  # Non-404 API failures stop publication.
    assert 'tags.intersection(container.get("tags", []))' in check
    assert "Unexpected GHCR package-version pagination URL" in check
    assert "imagetools inspect" not in check


def test_preview_floating_tag_is_updated_only_after_digest_verification():
    workflow = (ROOT / ".github/workflows/preview-publisher.yml").read_text()
    verify = workflow.index("- name: Pull by platform digest and verify actual AIO image")
    move_preview = workflow.index("- name: Point the floating Preview tag to the verified immutable digest")

    assert verify < move_preview
    assert 'target_tag=preview' in workflow
    assert 'docker buildx imagetools create --tag "$IMAGE:$target_tag" "$IMAGE@$INDEX_DIGEST"' in workflow
    assert 'needs.linux-amd64-preview-qualification.result == \'success\'' in workflow
    assert "codex/independent-analysis-camera-management" in workflow
    assert "codex/b2-r-reader-diagnostics" in workflow
    assert "codex/r5-bounded-analyzer-pipeline" in workflow
    assert "codex/c1-r-hevc-profile-activation" in workflow
    assert "codex/c1-r2-profile-probe-reliability" in workflow
    assert "codex/c1-r3-analyzer-activation" in workflow


def test_publisher_uses_only_exact_v2_push_workflow_identities_and_baseline_evidence():
    workflow = (ROOT / ".github/workflows/preview-publisher.yml").read_text()

    assert "preview-linux-amd64-push-v2.yml" in workflow
    assert "baseline-push-v2.yml" in workflow
    assert 'gh api --method GET "repos/$REPOSITORY/actions/runs"' in workflow
    assert 'gh api --method GET "repos/$REPOSITORY/actions/runs/$run_id/jobs"' in workflow
    assert "actions/workflows/$workflow_file" not in workflow
    assert "'Linux AMD64 Preview Push Qualification V2' 448331458 required-result" in workflow
    assert "'Baseline Regression Qualification V2' 448331457 compare" in workflow
    assert "'CI Push Qualification V2' 448331459 dashboard" in workflow
    for job in ("lint-and-test (3.12)", "lint-and-test (3.13)", "aio-image-qualification"):
        assert job in workflow
    assert '--jobs "$evidence/ci-jobs.json"' in workflow
    assert "python scripts/verify_preview_qualification.py resolve-run" in workflow
    assert "--workflow-path \"$workflow_path\"" in workflow
    assert "--workflow-name \"$workflow_name\"" in workflow
    assert "--workflow-id \"$workflow_id\"" in workflow
    assert "--repository \"$REPOSITORY\"" in workflow
    assert "--branch \"$branch_name\"" in workflow
    for branch in (
        "codex/independent-analysis-camera-management",
        "codex/b2-r-reader-diagnostics",
        "codex/r5-bounded-analyzer-pipeline",
        "codex/c1-r-hevc-profile-activation",
        "codex/c1-r2-profile-probe-reliability",
        "codex/c1-r3-analyzer-activation",
        "codex/c1-r4-unified-analysis",
        "codex/dashboard-i18n-global-auth",
        "codex/r2-upstream-integration",
        "codex/r2-1-inference-policy",
    ):
        assert branch in workflow
    assert 'for branch_name in "${branch_names[@]}"' in workflow
    assert "--source-sha \"$source_sha\"" in workflow
    assert "--required-job \"$required_job\"" in workflow
    assert "gh run download \"$qualification_run_id\"" in workflow
    assert "Actions qualification run-list lookup failed" in workflow
    assert "Actions qualification job-results lookup failed" in workflow
    assert "Baseline qualification artifact download failed" in workflow
    assert 'grep -Fxc "candidate=$source_sha"' in workflow
    assert "baseline=6ebdb322f4e32b20f77bed5a690a3884baf63698" in workflow
    assert "python scripts/verify_baseline_qualification.py" in workflow
    for result_log in (
        "baseline-ruff.log",
        "candidate-ruff.log",
        "baseline-full.log",
        "candidate-full.log",
        "baseline-timer-rerun.log",
        "candidate-timer-rerun.log",
    ):
        assert result_log in workflow
    assert 'branchLinuxAmd64PreviewWorkflowId' in workflow
    assert 'branchBaselineQualificationWorkflowId' in workflow
    assert "preview-linux-amd64-push.yml" not in workflow
    assert "phase1-baseline-qualification.yml --branch" not in workflow


def test_container_heredoc_is_interactive_and_requires_success_marker():
    ci = (ROOT / ".github/workflows/ci.yml").read_text()
    publisher = (ROOT / ".github/workflows/preview-publisher.yml").read_text()

    for workflow in (ci, publisher):
        assert 'docker run --rm -i --network none --entrypoint python' in workflow
        assert "AIO_IMAGE_QUALIFICATION_OK" in workflow
        assert "grep -Fxq 'AIO_IMAGE_QUALIFICATION_OK'" in workflow
        assert "RTSP_SAFETY_REGRESSION_OK" in workflow
        assert "RTSP_HEVC_PROFILE_ACTIVATION_OK" in workflow


def test_publisher_records_registry_index_platform_manifest_and_image_id_separately():
    workflow = (ROOT / ".github/workflows/preview-publisher.yml").read_text()

    assert "containerimage.digest" in workflow
    assert "oci_index_digest" in workflow
    assert "platform_manifest_digest" in workflow
    assert "image_id=" in workflow
    assert 'docker pull --platform linux/amd64 "$image_ref"' in workflow
    assert '"ociIndexDigest"' in workflow
    assert '"platformManifestDigest"' in workflow
    assert '"imageId"' in workflow


def test_amd64_preview_gate_is_separate_from_cross_platform_compatibility_results():
    preview = (ROOT / ".github/workflows/preview-linux-amd64.yml").read_text()
    ci = (ROOT / ".github/workflows/ci.yml").read_text()
    cross_platform_push = (ROOT / ".github/workflows/ci-push.yml").read_text()
    docs = (ROOT / "docs/preview-linux-amd64-qualification.md").read_text()

    preview_entry = (ROOT / ".github/workflows/preview-linux-amd64-push-v2.yml").read_text()
    assert "codex/independent-analysis-camera-management" in preview_entry
    assert "codex/b2-r-reader-diagnostics" in preview_entry
    assert "codex/r5-bounded-analyzer-pipeline" in preview_entry
    assert "codex/c1-r-hevc-profile-activation" in preview_entry
    assert "codex/c1-r2-profile-probe-reliability" in preview_entry
    assert "codex/c1-r3-analyzer-activation" in preview_entry
    assert "linux_amd64_preview: true" in preview
    for branch in ("main", "codex/onvif-independent-analysis", "codex/onvif-independent-analysis-clean"):
        assert f"- {branch}" in cross_platform_push
    assert "codex/independent-analysis-camera-management" not in cross_platform_push
    assert "codex/independent-analysis-camera-management" in (
        ROOT / ".github/workflows/ci-push-v2.yml"
    ).read_text()
    assert "codex/b2-r-reader-diagnostics" in (
        ROOT / ".github/workflows/ci-push-v2.yml"
    ).read_text()
    assert "codex/c1-r-hevc-profile-activation" in (
        ROOT / ".github/workflows/ci-push-v2.yml"
    ).read_text()
    assert "codex/c1-r2-profile-probe-reliability" in (
        ROOT / ".github/workflows/ci-push-v2.yml"
    ).read_text()
    assert "codex/c1-r3-analyzer-activation" in (
        ROOT / ".github/workflows/ci-push-v2.yml"
    ).read_text()
    assert "codex/r5-bounded-analyzer-pipeline" in (
        ROOT / ".github/workflows/ci-push-v2.yml"
    ).read_text()
    assert "linux_amd64_preview: false" in cross_platform_push
    assert "fromJSON(inputs.linux_amd64_preview" in ci
    assert "if: ${{ !inputs.linux_amd64_preview || matrix.runner" not in ci
    assert "macos-test.result == 'success'" in ci
    assert "continue-on-error" not in preview + ci
    assert "not an upstream" in docs
    assert "Linux ARM matrix entry" in docs
    assert "Cross-platform compatibility remains unqualified" in docs
    assert "exact SHA" in docs


def test_dashboard_publisher_checks_the_settings_contract_and_layout_smoke_artifacts():
    publisher = (ROOT / ".github/workflows/preview-publisher.yml").read_text()
    ci = (ROOT / ".github/workflows/ci.yml").read_text()
    browser = (ROOT / "web/browser-smoke.mjs").read_text()

    for label in ("Camera Settings", "Global Defaults", "Models / Runtime", "Diagnostics"):
        assert f"grep -Fq '{label}'" in publisher
    assert "grep -Fq 'Refresh profiles'" in publisher
    assert "grep -Fq 'Actual analysis frame:'" in publisher
    assert 'DASHBOARD_SCREENSHOT_DIR:' in ci
    assert 'dashboard-settings-viewports-' in ci
    for width in (1920, 1440, 1280, 1024, 390):
        assert str(width) in browser
    assert "Sign in failed. Confirm HTTPS access and the management password." in browser
    assert 'profileRefreshCsrf, "fixture-csrf-token"' in browser
    assert 'defaultsUpdateCsrf, "fixture-csrf-token"' in browser


def test_browser_smoke_covers_authenticated_async_profile_status_poll():
    app = (ROOT / "web/src/App.tsx").read_text()
    polling = (ROOT / "web/src/hooks/use-profile-operations.ts").read_text()
    browser = (ROOT / "web/browser-smoke.mjs").read_text()

    assert "profileOperations.track(" in app
    assert 'api/analysis/profile/operations/${op.id}' in polling
    assert 'response.status === 401' in polling
    assert 'status: "unconfirmed"' in polling
    assert "const profileOperationResponse = page.waitForResponse" in browser
    assert "await profileOperationResponse" in browser
    assert "assert.equal(profileOperationCsrf, undefined)" in browser
    assert 'profileOperationFetchSite, "same-origin"' in browser


def test_aio_qualification_builds_the_dashboard_bundle_tested_by_its_ci_job():
    ci = (ROOT / ".github/workflows/ci.yml").read_text()
    aio_job = ci.split("  aio-image-qualification:", 1)[1]

    stage_bundle = aio_job.index("- name: Stage the exact qualified Dashboard bundle for the AIO build")
    image_build = aio_job.index("- name: Build the AIO CPU image for linux/amd64")
    bundle_compare = aio_job.index("- name: Compare embedded Dashboard with the exact-source bundle artifact")

    assert "name: dashboard-bundle-${{ steps.source.outputs.sha }}" in aio_job
    assert stage_bundle < image_build < bundle_compare
    assert 'cmp "$RUNNER_TEMP/aio-qualification/image-index.html"' in aio_job


def test_aio_and_publisher_require_real_profile_restart_and_codec_cycles():
    for workflow in ("ci.yml", "preview-publisher.yml"):
        text = (ROOT / ".github/workflows" / workflow).read_text()
        assert 'bash scripts/qualify_profile_restart.sh "$' in text
        assert 'RTSP_${pair}_SWITCH_CYCLES_OK' in text
        assert 'H264_H264 H264_HEVC HEVC_H264 HEVC_HEVC' in text
    restart = (ROOT / "scripts/qualify_profile_restart.sh").read_text()
    assert 'docker start -a "$name"' in restart
    assert 'for phase in SAVED RESTORED' in restart
    assert 'RTSP_PROFILE_RESTART_${phase}_OK' in restart


def test_push_workflows_do_not_require_workflow_call_inputs_for_concurrency():
    for path in (
        ".github/workflows/ci-push.yml",
        ".github/workflows/preview-linux-amd64-push.yml",
        ".github/workflows/ci-push-v2.yml",
        ".github/workflows/preview-linux-amd64-push-v2.yml",
        ".github/workflows/baseline-push-v2.yml",
    ):
        workflow = (ROOT / path).read_text()
        concurrency = workflow.split("concurrency:", 1)[1].split("jobs:", 1)[0]
        assert "inputs." not in concurrency
        assert "github.sha" in concurrency

    ci = (ROOT / ".github/workflows/ci.yml").read_text()
    preview = (ROOT / ".github/workflows/preview-linux-amd64.yml").read_text()
    ci_triggers = ci.split("on:", 1)[1].split("permissions:", 1)[0]
    assert "workflow_call:" in ci
    assert "push:" not in ci_triggers
    assert "workflow_call:" in preview
    publisher = (ROOT / ".github/workflows/preview-publisher.yml").read_text()
    assert "preview-linux-amd64-push-v2.yml" in publisher
    assert "baseline-push-v2.yml" in publisher


def test_v2_push_entries_match_only_qualified_development_branches():
    branches = (
        "codex/independent-analysis-camera-management",
        "codex/b2-r-reader-diagnostics",
        "codex/r5-bounded-analyzer-pipeline",
        "codex/c1-r-hevc-profile-activation",
        "codex/c1-r2-profile-probe-reliability",
        "codex/c1-r3-analyzer-activation",
        "codex/c1-r4-unified-analysis",
        "codex/dashboard-i18n-global-auth",
        "codex/r2-upstream-integration",
        "codex/r2-1-inference-policy",
        "feature/r2.2-preview-ocr",
            "develop",
    )
    entries = (
        ".github/workflows/preview-linux-amd64-push-v2.yml",
        ".github/workflows/baseline-push-v2.yml",
        ".github/workflows/ci-push-v2.yml",
    )
    for path in entries:
        workflow = (ROOT / path).read_text()
        trigger = workflow.split("on:", 1)[1].split("permissions:", 1)[0]
        assert "push:" in trigger
        for branch in branches:
            assert f"- {branch}" in trigger
        assert trigger.count("- ") == len(branches)
        assert "workflow_dispatch:" not in trigger
        assert "pull_request:" not in trigger
        assert "permissions:\n  contents: read" in workflow
        assert "secrets." not in workflow
        assert "packages: write" not in workflow
        assert "actions/checkout" not in workflow
        assert "uses: ./.github/workflows/" in workflow
    for path in (
        ".github/workflows/preview-linux-amd64-push.yml",
        ".github/workflows/phase1-baseline-qualification.yml",
        ".github/workflows/ci-push.yml",
    ):
        assert all(branch not in (ROOT / path).read_text() for branch in branches)


def test_r2_preview_keeps_existing_floating_tag_and_protects_both_immutable_tags():
    workflow = (ROOT / ".github/workflows/preview-publisher.yml").read_text()
    assert "R2_PREVIEW_TAG:" in workflow
    assert 'tags.add(os.environ["R2_PREVIEW_TAG"])' in workflow
    assert 'tags.intersection(container.get("tags", []))' in workflow
    assert 'if [[ "$QUALIFIED_BRANCH" == codex/r2-upstream-integration ]]' in workflow
    assert 'target_tag="preview-$SOURCE_SHA"' in workflow
    assert 'docker buildx imagetools create --tag "$IMAGE:$target_tag" "$IMAGE@$INDEX_DIGEST"' in workflow
    assert '"previewTag": "$IMAGE:$PREVIEW_IMAGE_TAG"' in workflow


def test_real_media_ci_installs_ffprobe_without_replacing_pinned_ffmpeg():
    for name in ("ci.yml", "phase1-baseline-qualification.yml"):
        workflow = (ROOT / ".github/workflows" / name).read_text()
        assert "sudo apt-get install -y --no-install-recommends ffmpeg" in workflow
        assert "imageio-ffmpeg==0.8.1" in workflow
        assert '"$RUNNER_TEMP/bin/ffmpeg"' in workflow
        assert "ffprobe -hide_banner -version" in workflow
    assert "brew install ffmpeg" in (ROOT / ".github/workflows/ci.yml").read_text()


def test_r21_publishes_two_immutable_variants_after_qualification():
    workflow = (ROOT / ".github/workflows/preview-publisher.yml").read_text()
    intel = workflow.split("  publish-r21-intel:", 1)[1]
    assert "needs: [validate-release-ref, publish]" in intel
    assert "codex/r2-1-inference-policy" in intel
    assert "--target intel" in intel
    assert 'sha-$SOURCE_SHA-intel' in intel
    assert 'preview-$SOURCE_SHA-intel' in intel
    assert "Refuse existing Intel tags" in intel
    assert 'bash scripts/qualify_r21_image.sh "$ref" intel' in intel
    assert 'bash scripts/qualify_profile_restart.sh "$ref"' in intel
    assert 'bash scripts/qualify_r21_image.sh "$IMAGE@$PLATFORM_DIGEST" cpu' in workflow
    assert workflow.index("Verify R2.1 CPU inference") < workflow.index("Point the floating Preview tag")
    assert 'target_tag="preview-$SOURCE_SHA"' in workflow
    assert 'if [[ "$QUALIFIED_BRANCH" == codex/r2-upstream-integration ]]' in workflow
    assert "--tag \"$IMAGE:preview\"" not in intel


def test_r21_requires_strict_macos_and_homebrew_qualification():
    ci = (ROOT / ".github/workflows/ci-push-v2.yml").read_text()
    publisher = (ROOT / ".github/workflows/preview-publisher.yml").read_text()
    assert "github.ref_name != 'codex/r2-1-inference-policy'" in ci
    assert "uses: ./.github/workflows/homebrew.yml" in ci
    assert "'macos-test' 'generate' 'smoke-test (macos-latest)' 'smoke-test (macos-15-intel)'" in publisher


def test_r21_health_check_isolated_from_real_controller():
    script = (ROOT / "scripts/qualify_r21_image.sh").read_text()
    assert "--network none" in script
    assert "KEYSTONE_CONTROLLER_HOST=127.0.0.1" in script
    assert "KEYSTONE_CONTROLLER_FINGERPRINT=" in script
    assert "KEYSTONE_AIPORT_ENABLED=true" in script
    assert "KEYSTONE_EMBEDDINGS_ENABLED=false" in script
    assert "/healthz" in script
    assert "docker rm -f -v" in script


def test_personal_preview_requires_buildkit_provenance_and_oci_identity():
    workflow = (ROOT / ".github/workflows/preview-publisher.yml").read_text()
    assert "provenance_args=(--provenance=mode=min)" in workflow
    assert "attestation-digest" in workflow
    assert "verify-attestation" in workflow
    assert 'labels.get("org.opencontainers.image.source") == "https://github.com/404404/keystone"' in workflow
    assert 'labels.get("org.opencontainers.image.version") == "preview-" + sys.argv[2]' in workflow
