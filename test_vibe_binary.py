import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import vibe_binary  # noqa: E402


class OneCodePathTest(unittest.TestCase):
    """The same list drives every OS: no branch decides which names are tried."""

    def test_both_spellings_are_probed_everywhere(self):
        self.assertIn("vibe-acp", vibe_binary.SCRIPT_NAMES)
        self.assertIn("vibe-acp.exe", vibe_binary.SCRIPT_NAMES)

    def test_windows_spelling_found_via_path(self):
        with patch.dict(os.environ, {}, clear=True), \
                patch.object(shutil, "which", side_effect=lambda n: r"C:\tools\vibe-acp.exe" if n.endswith(".exe") else None):
            self.assertEqual(vibe_binary.find_on_path(), r"C:\tools\vibe-acp.exe")

    def test_dedupe_uses_the_filesystem_rules(self):
        same = [Path("/x/bin/vibe-acp"), Path("/x/bin/vibe-acp")]
        self.assertEqual(len(vibe_binary._dedupe(same)), 1)


class FindVibeAcpTest(unittest.TestCase):
    def test_override_wins_even_when_missing(self):
        with patch.dict(os.environ, {"VIBE_ACP_BIN": r"C:\nowhere\vibe-acp.exe"}), \
                patch.object(shutil, "which", return_value="/usr/bin/vibe-acp"):
            self.assertEqual(vibe_binary.find_vibe_acp(), r"C:\nowhere\vibe-acp.exe")

    def test_path_hit_is_used(self):
        with patch.dict(os.environ, {}, clear=True), \
                patch.object(shutil, "which", side_effect=lambda name: "/opt/bin/vibe-acp" if name == "vibe-acp" else None):
            self.assertEqual(vibe_binary.find_vibe_acp(), "/opt/bin/vibe-acp")

    def test_uv_tool_layout_is_probed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = root / "mistral-vibe" / "Scripts" / "vibe-acp.exe"
            script.parent.mkdir(parents=True)
            script.write_text("", encoding="utf-8")
            with patch.dict(os.environ, {"UV_TOOL_DIR": str(root)}, clear=True), \
                    patch.object(shutil, "which", return_value=None):
                self.assertEqual(Path(vibe_binary.find_vibe_acp()), script)

    def test_posix_tool_layout_is_probed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = root / "mistral-vibe" / "bin" / "vibe-acp"
            script.parent.mkdir(parents=True)
            script.write_text("", encoding="utf-8")
            with patch.dict(os.environ, {"UV_TOOL_DIR": str(root)}, clear=True), \
                    patch.object(shutil, "which", return_value=None):
                self.assertEqual(Path(vibe_binary.find_vibe_acp()), script)

    def test_nothing_found_is_empty_not_an_exception(self):
        with patch.dict(os.environ, {"UV_TOOL_DIR": ""}, clear=True), \
                patch.object(shutil, "which", return_value=None), \
                patch.object(vibe_binary.Path, "home", return_value=Path("/nonexistent-home")):
            self.assertEqual(vibe_binary.find_vibe_acp(), "")

    def test_uv_tool_dir_command_failure_is_survivable(self):
        failed = subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="boom")
        with patch.dict(os.environ, {}, clear=True), \
                patch.object(shutil, "which", side_effect=lambda n: "/usr/bin/uv" if n == "uv" else None), \
                patch.object(subprocess, "run", return_value=failed):
            roots = vibe_binary.tool_roots()
        self.assertIsInstance(roots, list)

    def test_home_layout_included(self):
        with patch.dict(os.environ, {}, clear=True), \
                patch.object(shutil, "which", return_value=None), \
                patch.object(vibe_binary, "_home", return_value=Path("/home/tester")):
            roots = vibe_binary.tool_roots()
        self.assertIn(Path("/home/tester/.local/share/uv/tools"), roots)

    def test_uv_tool_dir_result_is_used(self):
        ok = subprocess.CompletedProcess(args=[], returncode=0, stdout="/custom/tools\n", stderr="")
        with patch.dict(os.environ, {}, clear=True), \
                patch.object(shutil, "which", side_effect=lambda n: "/usr/bin/uv" if n == "uv" else None), \
                patch.object(subprocess, "run", return_value=ok):
            self.assertIn(Path("/custom/tools"), vibe_binary.tool_roots())


class VibeAcpVersionTest(unittest.TestCase):
    def test_returns_first_line(self):
        done = subprocess.CompletedProcess(args=[], returncode=0, stdout="vibe-acp 3.2.1\nnoise\n", stderr="")
        with patch.object(subprocess, "run", return_value=done):
            self.assertEqual(vibe_binary.vibe_acp_version("/usr/bin/vibe-acp"), "vibe-acp 3.2.1")

    def test_missing_binary_is_empty(self):
        with patch.object(subprocess, "run", side_effect=OSError("nope")):
            self.assertEqual(vibe_binary.vibe_acp_version("/usr/bin/vibe-acp"), "")

    def test_no_path_is_empty(self):
        self.assertEqual(vibe_binary.vibe_acp_version(""), "")


if __name__ == "__main__":
    unittest.main()
