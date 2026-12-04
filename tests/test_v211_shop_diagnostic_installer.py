from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def _normalized(path: Path) -> str:
    return path.read_text(encoding="utf-8").replace("\\\\", "\\")


def test_v211_shop_gpu_diagnostic_is_packaged_and_candidate_bound():
    build = _normalized(ROOT / "build_windows.ps1")
    installer = _normalized(ROOT / "installer_v211_experimental.iss")
    workflow = _normalized(
        ROOT / ".github" / "workflows" / "v211-four-engine-bridge-windows.yml"
    )
    runner = _normalized(ROOT / "tools" / "Run-V211-ShopGPU-Diagnostic.ps1")

    assert '$experimentalV211' in build
    assert '$shopDiagnosticSource = ".\\tools\\Run-V211-ShopGPU-Diagnostic.ps1"' in build
    assert 'Copy-Item -LiteralPath $shopDiagnosticSource -Destination $shopDiagnosticPackaged -Force' in build
    assert 'Shop GPU diagnostic script SHA256: $shopDiagnosticHash' in build
    assert '"/DCandidateSourceSha=$sourceCommit"' in build

    assert '#ifndef CandidateSourceSha' in installer
    assert 'Name: "{group}\\Run local GPU diagnostic"' in installer
    assert 'Filename: "{sys}\\WindowsPowerShell\\v1.0\\powershell.exe"' in installer
    assert '-ExpectedCandidateSha ""{#CandidateSourceSha}""' in installer
    assert 'WorkingDir: "{app}"' in installer
    assert 'Source: "dist\\NiyomsilAIEnhancer\\*"' in installer

    assert "Verify packaged shop GPU diagnostic launcher and exact candidate binding" in workflow
    assert "$packagedScript = '.\\dist\\NiyomsilAIEnhancer\\Run-V211-ShopGPU-Diagnostic.ps1'" in workflow
    assert "Packaged shop GPU diagnostic script differs from the reviewed source." in workflow
    assert "Shop GPU diagnostic script SHA256:" in workflow
    assert "tests/test_v211_shop_diagnostic_installer.py" in workflow

    assert "[string]$ExpectedCandidateSha" in runner
    assert "if ($installedSourceSha -ne $ExpectedCandidateSha)" in runner
    assert "The diagnostic output directory must be new or empty" in runner


def test_v211_diagnostic_shortcut_is_only_for_the_experimental_installer():
    installer = _normalized(ROOT / "installer_v211_experimental.iss")
    stable_v2 = _normalized(ROOT / "installer_v2.iss")
    v1 = _normalized(ROOT / "installer.iss")

    assert "Run local GPU diagnostic" in installer
    assert "Run local GPU diagnostic" not in stable_v2
    assert "Run local GPU diagnostic" not in v1


def test_v211_diagnostic_packaging_does_not_bundle_native_engine_assets():
    installer = _normalized(ROOT / "installer_v211_experimental.iss")
    build = _normalized(ROOT / "build_windows.ps1")

    assert 'Source: "dist\\NiyomsilAIEnhancer\\*"' in installer
    assert "Run-V211-ShopGPU-Diagnostic.ps1" in build
    assert "real_esrgan*.zip" not in build
    assert "waifu2x*.zip" not in build
    assert "real_cugan*.zip" not in build
    assert "anime4k*.zip" not in build
