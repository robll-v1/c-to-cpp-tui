from __future__ import annotations
import codecs
import shutil
import subprocess
import sys
import tempfile
import unittest
from io import StringIO
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'c_to_cpp.py'
FIXTURES = ROOT / 'tests' / 'fixtures' / 'c_to_cpp'

sys.path.insert(0, str(ROOT))

from c_to_cpp import (  # noqa: E402
    CToCppConverter,
    ConversionConfig,
    TuiState,
    _build_help_frame,
    _build_tui_frame,
    _build_parser,
    _clear_screen,
    _default_output_path,
    _execute_tui_command,
    _footer_plain,
    _help_footer_plain,
    _refresh_tui_preview,
    _should_launch_tui,
    _status_badges_plain,
    _tui_menu_lines,
    _truncate_for_tui,
    _tui_banner_plain_lines,
    _ui_chars,
)


class CToCppTests(unittest.TestCase):
    def fixture_text(self, name: str) -> str:
        return (FIXTURES / name).read_text(encoding='utf-8-sig')

    def run_cli(self, *args: str, input_text: str | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            input=input_text,
            text=True,
            capture_output=True,
            cwd=str(ROOT),
        )

    def compile_cpp(self, source: str) -> None:
        compiler = shutil.which('clang++')
        if not compiler:
            self.skipTest('clang++ not available')
        with tempfile.TemporaryDirectory() as td:
            cpp_path = Path(td) / 'sample.cpp'
            exe_path = Path(td) / 'sample.exe'
            cpp_path.write_text(source, encoding='utf-8')
            proc = subprocess.run(
                [compiler, '-std=c++17', str(cpp_path), '-o', str(exe_path)],
                capture_output=True,
                text=True,
                cwd=td,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_safe_basics_fixture(self) -> None:
        source = self.fixture_text('safe_basics_input.c')
        expected = self.fixture_text('safe_basics_expected.cpp')
        result = CToCppConverter().convert_detailed(source, ConversionConfig())
        self.assertEqual(result.text, expected)
        self.assertEqual(result.warnings, [])

    def test_enum_fixture_with_enum_class(self) -> None:
        source = self.fixture_text('enum_input.c')
        expected = self.fixture_text('enum_expected.cpp')
        result = CToCppConverter().convert_detailed(source, ConversionConfig(use_enum_class=True))
        self.assertEqual(result.text, expected)
        self.assertEqual(result.warnings, [])

    def test_macro_fixture_with_warning(self) -> None:
        source = self.fixture_text('macro_input.c')
        expected = self.fixture_text('macro_expected.cpp')
        result = CToCppConverter().convert_detailed(source, ConversionConfig(convert_macros=True))
        self.assertEqual(result.text, expected)
        self.assertTrue(any('function-like macros' in warning for warning in result.warnings))

    def test_class_style_preserves_public_access_and_compiles(self) -> None:
        source = (
            'typedef struct Person {\n'
            '    int age;\n'
            '} Person;\n'
            'int main(void) { Person p; p.age = 1; return p.age; }\n'
        )
        result = CToCppConverter().convert_detailed(source, ConversionConfig(struct_style='class'))
        self.assertIn('class Person', result.text)
        self.assertIn('public:', result.text)
        self.compile_cpp(result.text)

    def test_enum_class_compiles_after_reference_rewrite(self) -> None:
        source = (
            'typedef enum { RED, BLUE } Color;\n'
            'int main(void) { Color c = RED; return c == BLUE; }\n'
        )
        result = CToCppConverter().convert_detailed(source, ConversionConfig(use_enum_class=True))
        self.assertIn('enum class Color', result.text)
        self.assertIn('Color::RED', result.text)
        self.assertIn('Color::BLUE', result.text)
        self.compile_cpp(result.text)

    def test_enum_class_downgrades_on_label_context(self) -> None:
        source = (
            'typedef enum { RED, BLUE } Color;\n'
            'int main(void) {\n'
            'RED:\n'
            '    return 0;\n'
            '}\n'
        )
        result = CToCppConverter().convert_detailed(source, ConversionConfig(use_enum_class=True))
        self.assertNotIn('enum class Color', result.text)
        self.assertTrue(any('Skipped enum class upgrade' in warning for warning in result.warnings))

    def test_check_exit_code_is_zero_without_warnings(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / 'clean.c'
            src.write_text('void *p = NULL;\n', encoding='utf-8')
            proc = self.run_cli('--check', str(src))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, '')
        self.assertIn('[info]', proc.stderr)

    def test_check_exit_code_is_one_with_warnings(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / 'warn.c'
            src.write_text('#define MAX(a,b) ((a)>(b)?(a):(b))\n', encoding='utf-8')
            proc = self.run_cli('--check', str(src))
        self.assertEqual(proc.returncode, 1)
        self.assertIn('[warn]', proc.stderr)

    def test_utf8_sig_round_trip_preserves_bom(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / 'bom.c'
            out = Path(td) / 'bom.cpp'
            src.write_bytes(codecs.BOM_UTF8 + 'void *p = NULL;\n'.encode('utf-8'))
            proc = self.run_cli(str(src), '-o', str(out), '--quiet')
            self.assertEqual(proc.returncode, 0, proc.stderr)
            raw = out.read_bytes()
            self.assertTrue(raw.startswith(codecs.BOM_UTF8))
            self.assertIn('nullptr', raw.decode('utf-8-sig'))

    def test_gb18030_round_trip_preserves_encoding_and_crlf(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / 'gb.c'
            out = Path(td) / 'gb.cpp'
            payload = 'const char *s = "你好";\r\nvoid *p = NULL;\r\n'
            src.write_bytes(payload.encode('gb18030'))
            proc = self.run_cli(str(src), '-o', str(out), '--quiet')
            self.assertEqual(proc.returncode, 0, proc.stderr)
            raw = out.read_bytes()
            decoded = raw.decode('gb18030')
            self.assertIn('nullptr', decoded)
            self.assertIn('\r\n', decoded)


    def test_default_output_path_uses_cpp_suffix(self) -> None:
        self.assertEqual(_default_output_path('demo.c'), 'demo.cpp')
        self.assertEqual(_default_output_path('demo'), 'demo.cpp')
        self.assertEqual(_default_output_path(''), '')

    def test_parser_accepts_tui_without_input(self) -> None:
        args = _build_parser().parse_args(['--tui'])
        self.assertTrue(args.tui)
        self.assertIsNone(args.input)

    def test_parser_accepts_stdout_flag(self) -> None:
        args = _build_parser().parse_args(['demo.c', '--stdout'])
        self.assertTrue(args.stdout)
        self.assertEqual(args.input, 'demo.c')

    def test_should_launch_tui_without_args_in_tty(self) -> None:
        args = _build_parser().parse_args([])
        with mock.patch('sys.stdin.isatty', return_value=True), mock.patch('sys.stdout.isatty', return_value=True):
            self.assertTrue(_should_launch_tui(args))

    def test_should_launch_tui_with_input_only_in_tty(self) -> None:
        args = _build_parser().parse_args(['demo.c'])
        with mock.patch('sys.stdin.isatty', return_value=True), mock.patch('sys.stdout.isatty', return_value=True):
            self.assertTrue(_should_launch_tui(args))

    def test_should_not_launch_tui_for_explicit_cli_flags(self) -> None:
        with mock.patch('sys.stdin.isatty', return_value=True), mock.patch('sys.stdout.isatty', return_value=True):
            self.assertFalse(_should_launch_tui(_build_parser().parse_args(['demo.c', '--check'])))
            self.assertFalse(_should_launch_tui(_build_parser().parse_args(['demo.c', '-o', 'demo.cpp'])))
            self.assertFalse(_should_launch_tui(_build_parser().parse_args(['demo.c', '--stdout'])))

    def test_tui_banner_contains_title_and_paths(self) -> None:
        state = TuiState(input_path='demo.c', output_path='demo.cpp', use_enum_class=True)
        lines = _tui_banner_plain_lines(state, 120)
        joined = '\n'.join(lines)
        self.assertIn('c_to_cpp TUI', joined)
        self.assertIn('Input: demo.c', joined)
        self.assertIn('Output: demo.cpp', joined)
        self.assertIn('Slash commands:', joined)

    def test_status_badges_plain_include_counts(self) -> None:
        state = TuiState(input_path='demo.c', output_path='demo.cpp', notes=['a', 'b'], warnings=['w'])
        badges = _status_badges_plain(state)
        joined = ' '.join(badges)
        self.assertIn('INPUT', joined)
        self.assertIn('WARN', joined)
        self.assertIn('1', joined)

    def test_truncate_for_tui_uses_ascii_ellipsis(self) -> None:
        self.assertEqual(_truncate_for_tui('abcdef', 5), 'ab...')

    def test_ui_chars_ascii_fallback_contains_no_question_marks(self) -> None:
        chars = _ui_chars()
        joined = ''.join(chars.values())
        self.assertNotIn('?', joined)

    def test_build_tui_frame_contains_sections(self) -> None:
        state = TuiState(input_path='demo.c', output_path='demo.cpp', message='ok')
        frame = _build_tui_frame(state, 0)
        self.assertIn('Session', frame)
        self.assertIn('Preview', frame)
        self.assertIn('Messages', frame)

    def test_tui_menu_contains_help_before_quit(self) -> None:
        state = TuiState()
        menu = _tui_menu_lines(state)
        self.assertIn('/help', menu)
        self.assertLess(menu.index('/help'), menu.index('/quit'))

    def test_tui_menu_includes_preview_mode_and_hotkeys(self) -> None:
        state = TuiState(preview_mode='source')
        menu = _tui_menu_lines(state)
        self.assertIn('/open <file.c>', menu)
        self.assertIn('/preview source', menu)

    def test_refresh_tui_preview_updates_source_and_converted_text(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / 'demo.c'
            src.write_text('void *p = NULL;\n', encoding='utf-8')
            state = TuiState(input_path=str(src))
            source_info, result = _refresh_tui_preview(state)
        self.assertIsNotNone(source_info)
        self.assertIsNotNone(result)
        self.assertIn('NULL', state.source_preview)
        self.assertIn('nullptr', state.preview)

    def test_execute_tui_command_open_updates_input_and_output(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / 'demo.c'
            src.write_text('void *p = NULL;\n', encoding='utf-8')
            state = TuiState()
            should_quit = _execute_tui_command(state, f'/open "{src}"')
        self.assertFalse(should_quit)
        self.assertEqual(state.input_path, str(src))
        self.assertEqual(state.output_path, str(src.with_suffix('.cpp')))
        self.assertIn('nullptr', state.preview)

    def test_execute_tui_command_preview_switches_mode(self) -> None:
        state = TuiState(preview_mode='converted')
        should_quit = _execute_tui_command(state, '/preview source')
        self.assertFalse(should_quit)
        self.assertEqual(state.preview_mode, 'source')
        self.assertEqual(state.last_command, '/preview source')

    def test_help_frame_contains_help_sections(self) -> None:
        state = TuiState(active_view='help')
        frame = _build_help_frame(state)
        self.assertIn('Help', frame)
        self.assertIn('What It Does', frame)
        self.assertIn('Slash Commands', frame)
        self.assertIn('Examples', frame)
        self.assertIn('Known Limits', frame)
        self.assertNotIn('Preview (Converted)', frame)
        self.assertNotIn('Messages', frame)

    def test_help_footer_differs_from_main_footer(self) -> None:
        self.assertNotEqual(_footer_plain(120), _help_footer_plain(120))
        self.assertIn('Back', _help_footer_plain(120))

    def test_help_state_renders_help_view(self) -> None:
        state = TuiState(active_view='help')
        frame = _build_help_frame(state)
        self.assertIn('Status: Help page', frame)
        self.assertNotIn('Session', frame)
        self.assertIn('[Enter] Back', frame)

    def test_footer_mentions_preview_hotkey(self) -> None:
        self.assertIn('[/] Command', _footer_plain(120))
        self.assertIn('/convert', _footer_plain(120))

    def test_clear_screen_uses_ansi_when_supported(self) -> None:
        buffer = StringIO()
        with mock.patch('c_to_cpp._supports_ansi_terminal', return_value=True), mock.patch('sys.stdout', buffer):
            _clear_screen(full=False)
        self.assertEqual(buffer.getvalue(), '\x1b[H\x1b[J')


if __name__ == '__main__':
    unittest.main()
