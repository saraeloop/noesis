from scripts.validate_exports import main


def test_strict_exports_detect_real_drift(tmp_path):
    package = tmp_path / "noesis"
    package.mkdir()
    (package / "approvals.py").touch()
    doc = tmp_path / "api.mdx"
    args = ["--strict", "--docs-root", str(tmp_path), "--package-root", str(package)]
    doc.write_text("`noesis.approvals` reads `noesis.toml`")
    assert main(args) == 0
    doc.write_text("`noesis.toml`")
    assert main(args) == 1
    doc.write_text("`noesis.approvals` and `noesis.removed`")
    assert main(args) == 1
