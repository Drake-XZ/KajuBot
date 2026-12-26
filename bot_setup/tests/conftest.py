import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tools"), str(ROOT / "tests/stubs"), str(ROOT / "plugins")]


# These legacy scripts run on import, some calling sys.exit. Run separately with python -I.
collect_ignore = [
    f"test_{name}.py"
    for name in """
address_book bili body_accounts browse chat_search docs douyin dykeeper follow_through_receipts gemsig
kaju_core kaju_dm kaju_heart kaju_learn keepsake_expiry localstt loops memes meme_patch memory_carry
memory_review memory_weight memsea model_router music omni persona plugins qzone qzone_nightly router_chain
selffacts shelf style_identity terminate tidy_ctx video_vision working_transcript
""".split()
]


@pytest.fixture(autouse=True)
def STUB_DATA(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "stub"
    path.mkdir()
    monkeypatch.delenv("KAJU_DATA", raising=False)
    monkeypatch.setenv("STUB_DATA", str(path))
    return path


@pytest.fixture
def KAJU_DATA(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "data"
    path.mkdir()
    monkeypatch.setenv("KAJU_DATA", str(path))
    return path
