from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_preview_publisher_fails_closed_when_immutable_tag_check_is_unavailable():
    workflow = (ROOT / ".github/workflows/preview-publisher.yml").read_text()
    check = workflow.split("- name: Refuse to replace an immutable SHA image tag", 1)[1]
    check = check.split("- name: Build and push the immutable linux/amd64 image", 1)[0]

    assert "https://api.github.com/user/packages/container/keystone/versions" in check
    assert 'exc.code == 404' in check
    assert 'raise\n' in check  # Non-404 API failures stop publication.
    assert 'tag in container.get("tags", [])' in check
    assert "Unexpected GHCR package-version pagination URL" in check
    assert "imagetools inspect" not in check


def test_preview_floating_tag_is_updated_only_after_digest_verification():
    workflow = (ROOT / ".github/workflows/preview-publisher.yml").read_text()
    verify = workflow.index("- name: Pull the pushed digest and verify image")
    move_preview = workflow.index("- name: Point the floating Preview tag to the verified immutable digest")

    assert verify < move_preview
    assert 'docker buildx imagetools create --tag "$IMAGE:preview" "$IMAGE@$DIGEST"' in workflow
