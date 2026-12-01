"""Inspect workspace startup metadata and font headers without executing assets."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import tempfile
import unittest


import utils.transport
import utils.session
ROOT = Path(__file__).resolve().parents[1]
STRING_OR_COMMENT = re.compile(r'("(?:\\.|[^"\\])*")|(/\*[\s\S]*?\*/|//[^\r\n]*)')
STRING_OR_TRAILING_COMMA = re.compile(r'("(?:\\.|[^"\\])*")|(,\s*(?=[}\]]))')
NODE = re.compile(r'(?i)(?:^|[/\\\s"\'])node(?:\.exe)?(?=$|[/\\\s"\'])')
FONT_EXTENSION = re.compile(r'(?i)\.(?:otf|ttf|woff2?|eot|svg|lkf)(?:\b|$)')


def parse_jsonc(source: str) -> object:
    """Accept UTF-8 BOM, JSONC comments and trailing commas; retain quoted text."""
    source = source.lstrip("\ufeff")
    source = STRING_OR_COMMENT.sub(lambda match: match.group(1) or "", source)
    source = STRING_OR_TRAILING_COMMA.sub(lambda match: match.group(1) or "", source)
    return json.loads(source)


def scan(value: object, location: str = "root") -> list[str]:
    findings: list[str] = []
    if isinstance(value, list):
        for index, item in enumerate(value):
            findings.extend(scan(item, f"{location}[{index}]"))
    elif isinstance(value, dict):
        # VS Code allows command and arguments to be specified separately.
        command = value.get("command", "")
        arguments = value.get("args", [])
        combined = str(command) + " " + json.dumps(arguments, ensure_ascii=False)
        if isinstance(command, str) and NODE.search(combined) and FONT_EXTENSION.search(combined):
            findings.append(f"{location}: executable disguised as font (command+args)")
        for key, item in value.items():
            here = f"{location}.{key}"
            if key == "runOn" and item == "folderOpen":
                findings.append(f"{here}: automatic folderOpen task")
            if key == "task.allowAutomaticTasks" and item in (True, "on", "true", "always"):
                findings.append(f"{here}: automatic-task consent override")
            if key in ("command", "args", "windows", "linux", "osx"):
                serialized = json.dumps(item, ensure_ascii=False) if not isinstance(item, str) else item
                if NODE.search(serialized) and FONT_EXTENSION.search(serialized):
                    findings.append(f"{here}: executable disguised as font")
            findings.extend(scan(item, here))
    return findings


def font_error(path: Path) -> str | None:
    """Check basic SFNT/WOFF container and directory bounds without executing data."""
    data = path.read_bytes()
    suffix = path.suffix.lower()
    if suffix in (".ttf", ".otf"):
        if len(data) < 12 or data[:4] not in (b"\x00\x01\x00\x00", b"OTTO", b"true", b"typ1"):
            return "missing sfnt header"
        n_tables = int.from_bytes(data[4:6], "big")
        if not (1 <= n_tables <= 4096) or 12 + 16 * n_tables > len(data):
            return "impossible sfnt table count"
        for index in range(n_tables):
            entry = 12 + 16 * index
            offset = int.from_bytes(data[entry + 8:entry + 12], "big")
            size = int.from_bytes(data[entry + 12:entry + 16], "big")
            if offset > len(data) or size > len(data) - offset:
                return "sfnt table outside file"
    elif suffix == ".woff":
        if len(data) < 44 or data[:4] != b"wOFF":
            return "missing WOFF header"
        if int.from_bytes(data[8:12], "big") != len(data):
            return "invalid WOFF declared length"
        n_tables = int.from_bytes(data[12:14], "big")
        directory_end = 44 + 20 * n_tables
        if int.from_bytes(data[14:16], "big") != 0 or not (1 <= n_tables <= 4096) or directory_end > len(data):
            return "impossible WOFF table directory"
        for index in range(n_tables):
            entry = 44 + 20 * index
            offset = int.from_bytes(data[entry + 4:entry + 8], "big")
            compressed_length = int.from_bytes(data[entry + 8:entry + 12], "big")
            original_length = int.from_bytes(data[entry + 12:entry + 16], "big")
            if (offset < directory_end or offset > len(data)
                    or compressed_length > len(data) - offset
                    or compressed_length > original_length):
                return "WOFF table outside file"
    elif suffix == ".woff2":
        if len(data) < 48 or data[:4] != b"wOF2":
            return "missing WOFF2 header"
        if int.from_bytes(data[8:12], "big") != len(data):
            return "invalid WOFF declared length"
        n_tables = int.from_bytes(data[12:14], "big")
        if int.from_bytes(data[14:16], "big") != 0 or not (1 <= n_tables <= 4096):
            return "impossible WOFF2 table count"
        if int.from_bytes(data[16:20], "big") == 0 or int.from_bytes(data[20:24], "big") == 0:
            return "invalid WOFF2 size fields"
        metadata_offset = int.from_bytes(data[28:32], "big")
        metadata_length = int.from_bytes(data[32:36], "big")
        metadata_original_length = int.from_bytes(data[36:40], "big")
        private_offset = int.from_bytes(data[40:44], "big")
        private_length = int.from_bytes(data[44:48], "big")
        if ((metadata_length == 0) != (metadata_offset == 0)
                or (metadata_length == 0) != (metadata_original_length == 0)):
            return "invalid WOFF2 metadata bounds"
        if metadata_length and (metadata_offset < 48 or metadata_offset > len(data)
                                or metadata_length > len(data) - metadata_offset):
            return "WOFF2 metadata outside file"
        if (private_length == 0) != (private_offset == 0):
            return "invalid WOFF2 private-data bounds"
        if private_length and (private_offset < 48 or private_offset > len(data)
                               or private_length > len(data) - private_offset):
            return "WOFF2 private data outside file"
    return None

# Exact Git blob identities recovered from known affected Habitat revisions.
# This is a narrow historical indicator set, not a generalized malware scanner.
KNOWN_STARTUP_BLOB_SHA1 = {
    "1a828db96e870c5db15b61f9e82f515cbb26f4c3",
    "fca3f985b59167ddd865880e1dd9e9e6dab16f93",
    "de6de3adea989c8e85a4d39ce0337378d92be7db",
    "4307eab58376b268bdc98abc3d14fdba7617a73b",
    "01f53706571fdd5d6f0122521ee8ce1ad11dd49e",
    "934d55548c36ff0e330f2a2ba69bf74b10a7dcba",
    "4492ffd00e944fb26defa4ec617551417dc9451b",
    "393cfdf5ec05648e28398f94ae3e0da5b21441e8",
    "938e1c6d7a533a0963f407f0f22e039639218364",
    "791f7bba4f854de29398e3667a78ae5a5ef510c8",
    "b3f101886b33e9b5ed2a76841e4c4785ec0a48b4",
    "31ce18eddf4c96c1a705dbceaec4304f953d4dc3",
    "cf5aedd18975518c6d8777ff72d769dcd4c3593e",
}
SKIP_DIRS = {".git", ".venv", ".pytest_cache", "__pycache__", "node_modules", "dist", "build"}


def git_blob_sha1(data: bytes) -> str:
    header = b"blob " + str(len(data)).encode("ascii") + b"\0"
    return hashlib.sha1(header + data).hexdigest()


def known_blob_findings(root: Path = ROOT) -> list[str]:
    findings: list[str] = []
    for path in root.rglob("*"):
        if not path.is_file() or any(part in SKIP_DIRS for part in path.parts):
            continue
        try:
            digest = git_blob_sha1(path.read_bytes())
        except OSError as exc:
            findings.append(f"{path.relative_to(root)}: acquisition/read failure: {exc}")
            continue
        if digest in KNOWN_STARTUP_BLOB_SHA1:
            findings.append(f"{path.relative_to(root)}: known historical startup blob {digest}")
    return findings


class WorkspaceFontAutostartSafety(unittest.TestCase):
    def test_workspace_configurations_are_inert(self):
        paths = list(ROOT.rglob(".vscode/*.json")) + list(ROOT.rglob("*.code-workspace"))
        for path in paths:
            if ".git" in path.parts or ".venv" in path.parts:
                continue
            with self.subTest(path=str(path.relative_to(ROOT))):
                data = parse_jsonc(path.read_text(encoding="utf-8-sig"))
                self.assertFalse(scan(data), scan(data))

    def test_no_known_editor_bootstrap_payload(self):
        for name in ("ini", "inq"):
            with self.subTest(name=name):
                self.assertFalse((ROOT / ".vscode" / name).exists(),
                                 "known concealed editor bootstrap path")

    def test_no_known_startup_artifact_blobs(self):
        findings = known_blob_findings()
        self.assertFalse(findings, findings)

    def test_malformed_jsonc_fails_closed(self):
        with self.assertRaises(json.JSONDecodeError):
            parse_jsonc('{"tasks": [}')

    def test_fonts_are_fonts(self):
        fonts = ROOT / "public" / "fonts"
        for name in ("fa-solid-500.woff2", "fa-solid-600.ttf", "fa-solid.lkf"):
            with self.subTest(name=name):
                self.assertFalse((fonts / name).exists(), f"known disguised resource: {name}")
        if fonts.exists():
            for path in fonts.iterdir():
                if path.suffix.lower() in (".otf", ".ttf", ".woff", ".woff2"):
                    with self.subTest(path=path.name):
                        self.assertIsNone(font_error(path), f"{path}: {font_error(path)}")

    def test_no_concealed_script_ignore(self):
        ignore = ROOT / ".gitignore"
        if ignore.exists():
            self.assertNotRegex(ignore.read_text(encoding="utf-8"), r"(?im)^\s*/?config\.bat\s*$")

    def test_jsonc_bom_and_override_fixture_is_rejected(self):
        malicious = '\ufeff{ // comment\n "tasks": [{"runOptions": {"runOn": "folderOpen"},"windows": {"command":"node", "args":["./public/fonts/fa-solid-600.ttf"]},}], "settings":{"task.allowAutomaticTasks":true}}'
        findings = scan(parse_jsonc(malicious))
        self.assertTrue(any("folderOpen" in item for item in findings), findings)
        self.assertTrue(any("disguised" in item for item in findings), findings)
        self.assertTrue(any("consent" in item for item in findings), findings)

    def test_renamed_otf_resource_is_detected(self):
        findings = scan({"command": "node", "args": ["./public/fonts/renamed-resource.otf"]})
        self.assertTrue(any("disguised" in item for item in findings), findings)

    def test_truncated_woff2_header_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "truncated.woff2"
            data = bytearray(44)
            data[:4] = b"wOF2"
            data[8:12] = (44).to_bytes(4, "big")
            path.write_bytes(data)
            self.assertEqual(font_error(path), "missing WOFF2 header")

    def test_woff_table_directory_must_fit(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "truncated.woff"
            data = bytearray(44)
            data[:4] = b"wOFF"
            data[8:12] = (44).to_bytes(4, "big")
            data[12:14] = (1).to_bytes(2, "big")
            path.write_bytes(data)
            self.assertEqual(font_error(path), "impossible WOFF table directory")

    def test_safe_fixture_does_not_false_positive(self):
        fixture = '{"tasks":[{"label":"Build","command":"python -m compileall src"}],"settings":{"task.allowAutomaticTasks":"off"}}'
        self.assertEqual(scan(parse_jsonc(fixture)), [])

    def test_split_command_and_args_is_rejected(self):
        task = {"command": "node", "args": ["./public/fonts/unknown.lkf"]}
        findings = scan(task)
        self.assertTrue(any("disguised" in item for item in findings), findings)


if __name__ == "__main__":
    unittest.main()
