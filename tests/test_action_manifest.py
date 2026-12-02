from pathlib import Path

from ruamel.yaml import YAML

ROOT = Path(__file__).resolve().parent.parent


def test_action_and_workflow_manifests_are_valid_yaml():
    yml = YAML(typ="safe")

    action = yml.load((ROOT / "action.yml").read_text(encoding="utf-8"))
    assert action["name"] == "diff-api-agent"
    assert len(action["description"]) <= 125
    assert action["branding"]["icon"] == "shield"
    assert action["branding"]["color"] == "blue"
    assert action["runs"]["using"] == "composite"
    assert "base-branch" in action["inputs"]
    assert "fuzz-header" in action["inputs"]

    simple = yml.load((ROOT / "examples/workflows/api-agent.yml").read_text(encoding="utf-8"))
    assert any(
        step.get("uses") == "novoodi/diff-api-agent@v0"
        for step in simple["jobs"]["agent"]["steps"]
    )

    services_wf = yml.load(
        (ROOT / "examples/workflows/api-agent-with-services.yml").read_text(encoding="utf-8")
    )
    job = services_wf["jobs"]["agent"]
    assert "postgres" in job["services"]
    assert "redis" in job["services"]
    assert any(step.get("uses") == "novoodi/diff-api-agent@v0" for step in job["steps"])
