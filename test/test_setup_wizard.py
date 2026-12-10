"""
Tests for src/setup_wizard.py: first-run interactive setup and PalServer
INI auto-detection, including LGSM's `serverfiles/` install layout.
"""

import os
from unittest.mock import MagicMock

import pytest
import yaml

from src.setup_wizard import _find_palserver_ini, interactive_setup


def _write_ini(path, content='OptionSettings=(Difficulty=None,AdminPassword="")'):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)


class TestFindPalserverIni:
    def test_finds_ini_directly_under_exe_dir(self, tmp_path):
        """Existing (non-LGSM) behavior: exe and ini share the same tree."""
        exe_path = str(tmp_path / "PalServer" / "PalServer.exe")
        ini_path = (
            tmp_path
            / "PalServer"
            / "Pal"
            / "Saved"
            / "Config"
            / "LinuxServer"
            / "PalWorldSettings.ini"
        )
        _write_ini(ini_path)

        result = _find_palserver_ini(exe_path)

        assert result == str(ini_path)

    def test_finds_ini_under_serverfiles_lgsm_layout(self, tmp_path):
        """LGSM case: exe is the instance script; game files live in serverfiles/."""
        exe_path = str(tmp_path / "pwserver" / "pwserver")
        ini_path = (
            tmp_path
            / "pwserver"
            / "serverfiles"
            / "Pal"
            / "Saved"
            / "Config"
            / "LinuxServer"
            / "PalWorldSettings.ini"
        )
        _write_ini(ini_path)

        result = _find_palserver_ini(exe_path)

        assert result == str(ini_path)

    def test_prefers_direct_root_over_serverfiles(self, tmp_path):
        """If both layouts somehow have an ini, the direct exe_dir one wins."""
        exe_path = str(tmp_path / "pwserver" / "pwserver")
        direct_ini = (
            tmp_path
            / "pwserver"
            / "Pal"
            / "Saved"
            / "Config"
            / "LinuxServer"
            / "PalWorldSettings.ini"
        )
        serverfiles_ini = (
            tmp_path
            / "pwserver"
            / "serverfiles"
            / "Pal"
            / "Saved"
            / "Config"
            / "LinuxServer"
            / "PalWorldSettings.ini"
        )
        _write_ini(direct_ini)
        _write_ini(serverfiles_ini)

        result = _find_palserver_ini(exe_path)

        assert result == str(direct_ini)

    @pytest.mark.parametrize(
        ("exe_rel", "root_rel"),
        [
            (("PalServer", "PalServer.exe"), ("PalServer",)),
            (("pwserver", "pwserver"), ("pwserver", "serverfiles")),
        ],
    )
    def test_falls_back_to_default_ini(self, tmp_path, exe_rel, root_rel):
        exe_path = str(tmp_path.joinpath(*exe_rel))
        root = tmp_path.joinpath(*root_rel)
        _write_ini(root / "DefaultPalWorldSettings.ini", content="DEFAULT_CONTENT")

        result = _find_palserver_ini(exe_path)

        expected = (
            root / "Pal" / "Saved" / "Config" / "WindowsServer" / "PalWorldSettings.ini"
        )
        assert result == str(expected)
        assert expected.read_text(encoding="utf-8") == "DEFAULT_CONTENT"

    def test_returns_none_when_nothing_found(self, tmp_path):
        exe_path = str(tmp_path / "nothing_here" / "pwserver")
        assert _find_palserver_ini(exe_path) is None


class TestInteractiveSetupLGSM:
    @pytest.mark.parametrize(
        ("use_lgsm", "exe_rel", "expected_prompt", "unexpected_prompt"),
        [
            (True, ("pwserver", "pwserver"), "LGSM instance script", None),
            (False, ("PalServer", "PalServer.exe"), "PalServer.exe", "LGSM"),
        ],
    )
    def test_prompts_and_persists_lgsm_flag(
        self,
        tmp_path,
        monkeypatch,
        use_lgsm,
        exe_rel,
        expected_prompt,
        unexpected_prompt,
    ):
        exe_path = str(tmp_path.joinpath(*exe_rel))
        settings_path = str(tmp_path / "settings.yaml")

        answers = iter([exe_path, "adminpass123", "webpass123"])
        mock_input = MagicMock(side_effect=lambda prompt: next(answers))
        monkeypatch.setattr("builtins.input", mock_input)

        interactive_setup(settings_path, detected_exe=None, use_lgsm=use_lgsm)

        prompts = [call.args[0] for call in mock_input.call_args_list]
        assert expected_prompt in prompts[0]
        if unexpected_prompt:
            assert unexpected_prompt not in prompts[0]

        with open(settings_path, "r") as f:
            saved = yaml.safe_load(f)
        assert saved["palserver"]["useLGSM"] is use_lgsm
        assert saved["palserver"]["exePath"] == exe_path

    @pytest.mark.parametrize(
        ("quote", "use_lgsm", "exe_rel"),
        [
            ('"', False, ("PalServer", "PalServer.exe")),
            ("'", False, ("PalServer", "PalServer.exe")),
            ('"', True, ("pwserver", "pwserver")),
        ],
    )
    def test_quoted_exe_path_is_stored_unquoted(
        self, tmp_path, monkeypatch, quote, use_lgsm, exe_rel
    ):
        """A path pasted with wrapping quotes must not keep them."""
        exe_path = str(tmp_path.joinpath(*exe_rel))
        settings_path = str(tmp_path / "settings.yaml")

        answers = iter([f"{quote}{exe_path}{quote}", "adminpass123", "webpass123"])
        mock_input = MagicMock(side_effect=lambda prompt: next(answers))
        monkeypatch.setattr("builtins.input", mock_input)

        interactive_setup(settings_path, detected_exe=None, use_lgsm=use_lgsm)

        with open(settings_path, "r") as f:
            saved = yaml.safe_load(f)
        assert saved["palserver"]["exePath"] == exe_path
