from pathlib import Path

import pytest
import yaml


@pytest.mark.parametrize("slot", (1, 2, 3))
def test_slot_workflow_is_valid_yaml_with_render_job(slot):
    path = Path(__file__).resolve().parents[1] / ".github" / "workflows" / f"curiostick-slot-{slot}.yml"
    workflow = yaml.safe_load(path.read_text(encoding="utf-8"))

    assert "publish-short" in workflow["jobs"]
    assert workflow["jobs"]["publish-short"]["runs-on"] == "ubuntu-latest"
