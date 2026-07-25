from pathlib import Path

SPEC_PATH = Path(__file__).resolve().parents[1] / "packaging" / "SerialTelnetBridge.spec"


def test_spec_filters_binaries_and_datas() -> None:
    spec_source = SPEC_PATH.read_text(encoding="utf-8")

    assert "filter_qt_toc_entries(analysis.binaries)" in spec_source
    assert "filter_qt_toc_entries(analysis.datas)" in spec_source
    assert "filtered_datas" in spec_source
