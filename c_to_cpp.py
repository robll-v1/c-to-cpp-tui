#!/usr/bin/env python3
"""
Safer small-file C -> C++ converter.

The goal is not to be a complete migration tool. Instead, it targets
single-file or small exercise-style C sources and performs a limited set of
high-confidence rewrites while reporting patterns that still need manual work.
"""

from __future__ import annotations

import argparse
import codecs
import dataclasses
import os
import re
import shutil
import sys
from collections import Counter
from typing import List, Literal, Tuple


@dataclasses.dataclass
class ConversionConfig:
    struct_style: str = "struct"
    use_enum_class: bool = False
    convert_macros: bool = False
    convert_null: bool = True
    safety_mode: Literal["conservative", "balanced"] = "balanced"
    report_warnings: bool = True
    rewrite_enum_references: bool = True


@dataclasses.dataclass
class TuiState:
    input_path: str = ""
    output_path: str = ""
    struct_style: str = "struct"
    use_enum_class: bool = False
    convert_macros: bool = False
    convert_null: bool = True
    safety_mode: Literal["conservative", "balanced"] = "balanced"
    message: str = "Ready. Set an input file; preview updates automatically."
    notes: list[str] = dataclasses.field(default_factory=list)
    warnings: list[str] = dataclasses.field(default_factory=list)
    preview: str = ""
    source_preview: str = ""
    preview_mode: Literal["converted", "source"] = "converted"
    active_view: Literal["main", "help"] = "main"
    last_command: str = ""


@dataclasses.dataclass(frozen=True)
class Segment:
    kind: str
    start: int
    end: int

    def slice(self, source: str) -> str:
        return source[self.start : self.end]


@dataclasses.dataclass
class SourceText:
    text: str
    encoding: str
    has_bom: bool
    newline: str | None


@dataclasses.dataclass
class ConversionResult:
    text: str
    notes: list[str]
    warnings: list[str]
    stats: dict[str, int]


@dataclasses.dataclass
class TransformResult:
    text: str
    notes: list[str] = dataclasses.field(default_factory=list)
    warnings: list[str] = dataclasses.field(default_factory=list)
    stats: Counter = dataclasses.field(default_factory=Counter)


@dataclasses.dataclass(frozen=True)
class Replacement:
    start: int
    end: int
    text: str


@dataclasses.dataclass(frozen=True)
class EnumDescriptor:
    name: str
    preferred_scope: str
    enumerators: tuple[str, ...]
    decl_range: tuple[int, int]
    keyword_range: tuple[int, int]


@dataclasses.dataclass
class EnumTypedefResult:
    text: str
    descriptors: list[EnumDescriptor] = dataclasses.field(default_factory=list)
    notes: list[str] = dataclasses.field(default_factory=list)
    warnings: list[str] = dataclasses.field(default_factory=list)
    stats: Counter = dataclasses.field(default_factory=Counter)


TransformationResult = Tuple[str, List[str]]


ATTRIBUTE_RE = re.compile(
    r"__attribute__\s*\(\(.*?\)\)|__declspec\s*\(.*?\)",
    re.DOTALL,
)
FUNCTION_MACRO_RE = re.compile(r"^\s*#\s*define\s+[A-Za-z_]\w*\(", re.MULTILINE)
MACRO_NAME_RE = re.compile(r"^\s*#\s*define\s+([A-Za-z_]\w*)\b", re.MULTILINE)
CONDITIONAL_DIRECTIVE_RE = re.compile(r"^\s*#\s*(if|ifdef|ifndef|elif)\b", re.MULTILINE)
TYPEDEF_TARGET_RE = re.compile(r"\btypedef\s+(struct|enum)\b")
RISKY_RUNTIME_RE = re.compile(r"\b(?:malloc|calloc|realloc|free)\s*\(")
DESIGNATED_INIT_RE = re.compile(r"\{[^{};]*\.[A-Za-z_]\w*\s*=", re.DOTALL)
DESIGNATED_INDEX_RE = re.compile(r"\{[^{};]*\[[^\]\n]+\]\s*=", re.DOTALL)
COMPOUND_LITERAL_RE = re.compile(
    r"\(\s*(?:const\s+)?(?:(?:struct|union|enum)\s+)?[A-Za-z_]\w*(?:\s*[*&]\s*)?\)\s*\{",
)
DECLARATION_PREFIX_RE = re.compile(
    r"""
    ^\s*
    (?:
        (?:const|volatile|static|extern|register|signed|unsigned|short|long|auto)\s+
    )*
    (?:
        (?:struct|enum(?:\s+class)?|class|union)\s+[A-Za-z_]\w*
        |
        [A-Za-z_]\w*
    )
    (?:\s*[*&]\s*)*
    (?:
        [A-Za-z_]\w*
        (?:\s*\[[^\]]*\])?
        \s*,\s*
    )*
    $
    """,
    re.VERBOSE,
)

_WINDOWS_VT_MODE_ENABLED: bool | None = None
_LAST_TERMINAL_TITLE: str | None = None


def _append_unique(items: list[str], value: str) -> None:
    if value not in items:
        items.append(value)


def _blank_preserve_newlines(text: str) -> str:
    return "".join(ch if ch in "\r\n" else " " for ch in text)


def _find_line_break(text: str, start: int) -> tuple[int, int]:
    i = start
    while i < len(text):
        ch = text[i]
        if ch == "\n":
            return i, i + 1
        if ch == "\r":
            if i + 1 < len(text) and text[i + 1] == "\n":
                return i, i + 2
            return i, i + 1
        i += 1
    return -1, -1


def _consume_string(text: str, start: int, quote: str) -> int:
    i = start + 1
    while i < len(text):
        ch = text[i]
        if ch == "\\":
            if i + 1 >= len(text):
                return len(text)
            if text[i + 1] == "\r" and i + 2 < len(text) and text[i + 2] == "\n":
                i += 3
            else:
                i += 2
            continue
        if ch == quote:
            return i + 1
        if ch in "\r\n":
            return i + 1
        i += 1
    return len(text)


def _consume_line_comment(text: str, start: int) -> int:
    _, next_index = _find_line_break(text, start)
    return len(text) if next_index == -1 else next_index


def _consume_block_comment(text: str, start: int) -> int:
    end = text.find("*/", start + 2)
    return len(text) if end == -1 else end + 2


def _consume_preprocessor(text: str, start: int) -> int:
    cursor = start
    while cursor < len(text):
        line_break, next_index = _find_line_break(text, cursor)
        if line_break == -1:
            return len(text)
        physical_end = line_break - 1 if line_break > cursor and text[line_break - 1] == "\r" else line_break
        continued = physical_end > cursor and text[physical_end - 1] == "\\"
        if not continued:
            return next_index
        cursor = next_index
    return len(text)


def scan_source(text: str) -> list[Segment]:
    segments: list[Segment] = []
    i = 0
    code_start = 0
    while i < len(text):
        line_start = i == 0 or text[i - 1] == "\n"
        if line_start:
            j = i
            while j < len(text) and text[j] in " \t\ufeff":
                j += 1
            if j < len(text) and text[j] == "#":
                if code_start < i:
                    segments.append(Segment("code", code_start, i))
                end = _consume_preprocessor(text, i)
                segments.append(Segment("preprocessor_line", i, end))
                i = end
                code_start = end
                continue

        ch = text[i]
        if ch in ('"', "'"):
            if code_start < i:
                segments.append(Segment("code", code_start, i))
            end = _consume_string(text, i, ch)
            kind = "string_literal" if ch == '"' else "char_literal"
            segments.append(Segment(kind, i, end))
            i = end
            code_start = end
            continue
        if text.startswith("//", i):
            if code_start < i:
                segments.append(Segment("code", code_start, i))
            end = _consume_line_comment(text, i)
            segments.append(Segment("line_comment", i, end))
            i = end
            code_start = end
            continue
        if text.startswith("/*", i):
            if code_start < i:
                segments.append(Segment("code", code_start, i))
            end = _consume_block_comment(text, i)
            segments.append(Segment("block_comment", i, end))
            i = end
            code_start = end
            continue
        i += 1

    if code_start < len(text):
        segments.append(Segment("code", code_start, len(text)))
    return segments


def build_code_mask(text: str) -> str:
    parts: list[str] = []
    for segment in scan_source(text):
        segment_text = segment.slice(text)
        if segment.kind == "code":
            parts.append(segment_text)
        else:
            parts.append(_blank_preserve_newlines(segment_text))
    return "".join(parts)


def _skip_string(src: str, start: int, quote: str) -> int:
    return _consume_string(src, start, quote)


def _skip_comment(src: str, start: int) -> int:
    if src.startswith("//", start):
        return _consume_line_comment(src, start)
    if src.startswith("/*", start):
        return _consume_block_comment(src, start)
    return start + 1


def _find_matching_brace(src: str, open_index: int) -> int:
    depth = 0
    i = open_index
    while i < len(src):
        ch = src[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return i
        elif ch in ('"', "'"):
            i = _skip_string(src, i, ch)
            continue
        elif ch == "/":
            i = _skip_comment(src, i)
            continue
        i += 1
    return -1


def _find_semicolon(src: str, start: int) -> int:
    i = start
    while i < len(src):
        line_start = i == 0 or src[i - 1] == "\n"
        if line_start:
            j = i
            while j < len(src) and src[j] in " \t\ufeff":
                j += 1
            if j < len(src) and src[j] == "#":
                i = _consume_preprocessor(src, i)
                continue
        ch = src[i]
        if ch == ";":
            return i
        if ch in ('"', "'"):
            i = _skip_string(src, i, ch)
            continue
        if ch == "/":
            i = _skip_comment(src, i)
            continue
        i += 1
    return -1


def _line_start_index(text: str, index: int) -> int:
    linefeed = text.rfind("\n", 0, index)
    carriage = text.rfind("\r", 0, index)
    return max(linefeed, carriage) + 1


def _line_indent(text: str, index: int) -> str:
    start = _line_start_index(text, index)
    return text[start:index]


def _strip_compiler_attributes(text: str) -> str:
    previous = None
    current = text
    while previous != current:
        previous = current
        current = ATTRIBUTE_RE.sub("", current)
    return current


def _parse_typedef_alias(alias_part: str) -> tuple[str | None, str | None]:
    clean = _strip_compiler_attributes(build_code_mask(alias_part)).strip()
    if not clean:
        return None, "missing alias after closing brace"
    if "," in clean:
        return None, "multiple aliases are not supported"
    if "*" in clean:
        return None, "pointer typedef aliases are not supported"
    if not re.fullmatch(r"[A-Za-z_]\w*", clean):
        return None, f"unsupported alias syntax '{clean}'"
    return clean, None


def _inject_public_access(body: str) -> str:
    if len(body) < 2 or body[0] != "{":
        return body
    tail = body[1:]
    if tail.startswith("\r\n"):
        return "{" + "\r\npublic:\r\n" + tail[2:]
    if tail.startswith("\n"):
        return "{" + "\npublic:\n" + tail[1:]
    if tail.startswith("\r"):
        return "{" + "\rpublic:\r" + tail[1:]
    spacer = "" if not tail or tail.startswith(" ") else " "
    return "{" + spacer + "public:" + tail


def _extract_enum_items(body: str) -> tuple[str, ...]:
    inner = body[1:-1]
    masked = build_code_mask(inner)
    names: list[str] = []
    for match in re.finditer(r"(?:^|,)\s*(?P<name>[A-Za-z_]\w*)\b", masked):
        name = match.group("name")
        if name not in names:
            names.append(name)
    return tuple(names)


def _previous_non_space_index(text: str, index: int) -> int | None:
    i = index
    while i >= 0:
        if not text[i].isspace():
            return i
        i -= 1
    return None


def _next_non_space_index(text: str, index: int) -> int | None:
    i = index
    while i < len(text):
        if not text[i].isspace():
            return i
        i += 1
    return None


def _previous_statement_start(text: str, index: int) -> int:
    anchors = [text.rfind(token, 0, index) for token in ";{}()"]
    return max(anchors) + 1


def _previous_identifier(text: str, index: int) -> str | None:
    previous = _previous_non_space_index(text, index)
    if previous is None:
        return None
    end = previous + 1
    start = end
    while start > 0 and (text[start - 1].isalnum() or text[start - 1] == "_"):
        start -= 1
    token = text[start:end]
    return token if token and re.fullmatch(r"[A-Za-z_]\w*", token) else None


def _looks_like_declaration_context(text: str, identifier_start: int) -> bool:
    statement_start = _previous_statement_start(text, identifier_start)
    prefix = text[statement_start:identifier_start]
    return bool(DECLARATION_PREFIX_RE.match(prefix))


def _looks_like_lvalue_context(text: str, identifier_start: int, identifier_end: int) -> bool:
    next_index = _next_non_space_index(text, identifier_end)
    if next_index is None:
        return False
    next_two = text[next_index : next_index + 2]
    if next_two in {"++", "--", "->"}:
        return True
    if text[next_index] == "=":
        return next_two not in {"==", "=>"}
    if text[next_index] in "[.":
        return True
    prev_word = _previous_identifier(text, identifier_start - 1)
    if text[next_index] == ":" and prev_word != "case":
        return True
    return False


def _in_ranges(ranges: list[tuple[int, int]], index: int) -> bool:
    return any(start <= index < end for start, end in ranges)


def _apply_replacements(text: str, replacements: list[Replacement]) -> str:
    unique: dict[tuple[int, int], Replacement] = {}
    for replacement in replacements:
        key = (replacement.start, replacement.end)
        if key not in unique:
            unique[key] = replacement
    ordered = sorted(unique.values(), key=lambda item: (item.start, item.end), reverse=True)
    previous_start = len(text) + 1
    output = text
    for replacement in ordered:
        if replacement.end > previous_start:
            raise ValueError("overlapping replacements are not supported")
        output = output[: replacement.start] + replacement.text + output[replacement.end :]
        previous_start = replacement.start
    return output


def _has_line_splice(text: str) -> bool:
    return "\\\n" in text or "\\\r\n" in text or text.rstrip().endswith("\\")


def _looks_like_simple_constant_expr(value: str, safety_mode: Literal["conservative", "balanced"]) -> bool:
    stripped = value.strip()
    if not stripped:
        return False
    if any(token in stripped for token in ("/*", "//", "#", "##", "?", ":", "{", "}", ";", "\\")):
        return False

    token_pattern = re.compile(
        r"""
        \s+
        |0[xX][0-9A-Fa-f]+[uUlL]*
        |\d+(?:\.\d+)?(?:[eE][+-]?\d+)?[fFlLuU]*
        |[A-Za-z_]\w*
        |"(?:\\.|[^"\\])*"
        |'(?:\\.|[^'\\])*'
        |<<|>>|&&|\|\||<=|>=|==|!=
        |[+\-*/%&|^~!().,]
        """,
        re.VERBOSE,
    )
    index = 0
    saw_identifier = False
    while index < len(stripped):
        match = token_pattern.match(stripped, index)
        if not match:
            return False
        token = match.group(0)
        if re.fullmatch(r"[A-Za-z_]\w*", token):
            saw_identifier = True
        index = match.end()
    if safety_mode == "conservative" and saw_identifier:
        return False
    return True

class IncludeTransformer:
    _MAP = {
        "assert.h": "cassert",
        "complex.h": "ccomplex",
        "ctype.h": "cctype",
        "errno.h": "cerrno",
        "float.h": "cfloat",
        "inttypes.h": "cinttypes",
        "limits.h": "climits",
        "locale.h": "clocale",
        "math.h": "cmath",
        "setjmp.h": "csetjmp",
        "signal.h": "csignal",
        "stdarg.h": "cstdarg",
        "stdbool.h": "cstdbool",
        "stddef.h": "cstddef",
        "stdint.h": "cstdint",
        "stdio.h": "cstdio",
        "stdlib.h": "cstdlib",
        "string.h": "cstring",
        "time.h": "ctime",
        "wchar.h": "cwchar",
        "wctype.h": "cwctype",
    }

    _PATTERN = re.compile(
        r"\A(?P<prefix>[ \t]*#\s*include\s*)<(?P<header>[^>\r\n]+)>(?P<suffix>[^\r\n]*)(?P<newline>\r\n|\r|\n)?\Z"
    )

    def apply(self, text: str, _: ConversionConfig) -> TransformResult:
        result = TransformResult(text=text)
        parts: list[str] = []
        for segment in scan_source(text):
            segment_text = segment.slice(text)
            if segment.kind != "preprocessor_line" or _has_line_splice(segment_text):
                parts.append(segment_text)
                continue
            match = self._PATTERN.match(segment_text)
            if not match:
                parts.append(segment_text)
                continue
            header = match.group("header").strip()
            mapped = self._MAP.get(header.lower())
            if not mapped or mapped == header:
                parts.append(segment_text)
                continue
            replacement = (
                f"{match.group('prefix')}<{mapped}>"
                f"{match.group('suffix')}{match.group('newline') or ''}"
            )
            parts.append(replacement)
            result.notes.append(f"#include <{header}> -> <{mapped}>")
            result.stats["include_rewrites"] += 1
        result.text = "".join(parts)
        return result


class MacroConstantTransformer:
    _PATTERN = re.compile(
        r"\A(?P<indent>[ \t]*)#\s*define\s+(?P<name>[A-Za-z_]\w*)(?P<gap>\s+)(?P<value>.*?)(?P<newline>\r\n|\r|\n)?\Z",
        re.DOTALL,
    )

    def apply(self, text: str, config: ConversionConfig) -> TransformResult:
        if not config.convert_macros:
            return TransformResult(text=text)

        result = TransformResult(text=text)
        parts: list[str] = []
        for segment in scan_source(text):
            segment_text = segment.slice(text)
            if segment.kind != "preprocessor_line" or _has_line_splice(segment_text):
                parts.append(segment_text)
                continue
            stripped = segment_text.lstrip()
            if FUNCTION_MACRO_RE.match(stripped):
                parts.append(segment_text)
                continue
            match = self._PATTERN.match(segment_text)
            if not match:
                parts.append(segment_text)
                continue
            value = match.group("value").strip()
            if not _looks_like_simple_constant_expr(value, config.safety_mode):
                parts.append(segment_text)
                continue
            replacement = (
                f"{match.group('indent')}constexpr auto {match.group('name')} = {value};"
                f"{match.group('newline') or ''}"
            )
            parts.append(replacement)
            result.notes.append(f"#define {match.group('name')} -> constexpr auto")
            result.stats["macro_rewrites"] += 1
        result.text = "".join(parts)
        return result


class NullPointerTransformer:
    _PATTERN = re.compile(r"\bNULL\b")

    def apply(self, text: str, config: ConversionConfig) -> TransformResult:
        if not config.convert_null:
            return TransformResult(text=text)

        result = TransformResult(text=text)
        parts: list[str] = []
        count = 0
        for segment in scan_source(text):
            segment_text = segment.slice(text)
            if segment.kind != "code":
                parts.append(segment_text)
                continue
            rewritten, delta = self._PATTERN.subn("nullptr", segment_text)
            parts.append(rewritten)
            count += delta
        result.text = "".join(parts)
        if count:
            result.notes.append("Replaced NULL with nullptr")
            result.stats["null_rewrites"] += count
        return result


class TypedefStructTransformer:
    _PATTERN = re.compile(r"\btypedef\s+struct(?:\s+(?P<tag>[A-Za-z_]\w*))?\s*\{", re.MULTILINE)

    def apply(self, text: str, config: ConversionConfig) -> TransformResult:
        result = TransformResult(text=text)
        search_from = 0
        while True:
            masked = build_code_mask(result.text)
            match = self._PATTERN.search(masked, search_from)
            if not match:
                break
            start = match.start()
            open_brace = match.end() - 1
            close_brace = _find_matching_brace(result.text, open_brace)
            if close_brace == -1:
                _append_unique(result.warnings, f"Skipped typedef struct at offset {start}: unmatched '{{'.")
                search_from = match.end()
                continue
            semi = _find_semicolon(result.text, close_brace + 1)
            if semi == -1:
                _append_unique(result.warnings, f"Skipped typedef struct at offset {start}: missing trailing ';'.")
                search_from = close_brace + 1
                continue

            alias, reason = _parse_typedef_alias(result.text[close_brace + 1 : semi])
            if reason or alias is None:
                _append_unique(result.warnings, f"Skipped typedef struct at offset {start}: {reason}.")
                search_from = semi + 1
                continue

            tag = match.group("tag")
            struct_name = tag or alias
            using_alias = alias if tag and alias != tag else None
            body = result.text[open_brace : close_brace + 1]
            keyword = config.struct_style
            if keyword == "class":
                body = _inject_public_access(body)
            indent = _line_indent(result.text, start)
            replacement = f"{indent}{keyword} {struct_name} {body};\n"
            if using_alias:
                replacement += f"{indent}using {alias} = {struct_name};\n"

            tail_start = semi + 1
            if tail_start < len(result.text) and result.text[tail_start] in "\r\n":
                if result.text[tail_start] == "\r" and tail_start + 1 < len(result.text) and result.text[tail_start + 1] == "\n":
                    tail_start += 2
                else:
                    tail_start += 1
            result.text = result.text[:start] + replacement + result.text[tail_start:]
            result.notes.append(f"Converted typedef struct {alias}")
            result.stats["typedef_struct_rewrites"] += 1
            search_from = start + len(replacement)
        return result


class TypedefEnumTransformer:
    _PATTERN = re.compile(r"\btypedef\s+enum(?:\s+(?P<tag>[A-Za-z_]\w*))?\s*\{", re.MULTILINE)

    def apply(self, text: str, _: ConversionConfig) -> EnumTypedefResult:
        result = EnumTypedefResult(text=text)
        search_from = 0
        while True:
            masked = build_code_mask(result.text)
            match = self._PATTERN.search(masked, search_from)
            if not match:
                break
            start = match.start()
            open_brace = match.end() - 1
            close_brace = _find_matching_brace(result.text, open_brace)
            if close_brace == -1:
                _append_unique(result.warnings, f"Skipped typedef enum at offset {start}: unmatched '{{'.")
                search_from = match.end()
                continue
            semi = _find_semicolon(result.text, close_brace + 1)
            if semi == -1:
                _append_unique(result.warnings, f"Skipped typedef enum at offset {start}: missing trailing ';'.")
                search_from = close_brace + 1
                continue

            alias, reason = _parse_typedef_alias(result.text[close_brace + 1 : semi])
            if reason or alias is None:
                _append_unique(result.warnings, f"Skipped typedef enum at offset {start}: {reason}.")
                search_from = semi + 1
                continue

            tag = match.group("tag")
            enum_name = tag or alias
            preferred_scope = alias if tag and alias != tag else enum_name
            using_alias = alias if tag and alias != tag else None
            body = result.text[open_brace : close_brace + 1]
            enumerators = _extract_enum_items(body)
            indent = _line_indent(result.text, start)
            replacement = f"{indent}enum {enum_name} {body};\n"
            if using_alias:
                replacement += f"{indent}using {alias} = {enum_name};\n"

            tail_start = semi + 1
            if tail_start < len(result.text) and result.text[tail_start] in "\r\n":
                if result.text[tail_start] == "\r" and tail_start + 1 < len(result.text) and result.text[tail_start + 1] == "\n":
                    tail_start += 2
                else:
                    tail_start += 1
            result.text = result.text[:start] + replacement + result.text[tail_start:]
            decl_end = start + len(replacement)
            keyword_start = start + len(indent)
            result.descriptors.append(
                EnumDescriptor(
                    name=enum_name,
                    preferred_scope=preferred_scope,
                    enumerators=enumerators,
                    decl_range=(start, decl_end),
                    keyword_range=(keyword_start, keyword_start + len("enum")),
                )
            )
            result.notes.append(f"Converted typedef enum {preferred_scope}")
            result.stats["typedef_enum_rewrites"] += 1
            search_from = decl_end
        return result

class EnumClassUpgrader:
    def apply(
        self,
        text: str,
        config: ConversionConfig,
        descriptors: list[EnumDescriptor],
    ) -> TransformResult:
        result = TransformResult(text=text)
        if not config.use_enum_class or not descriptors:
            return result
        if not config.rewrite_enum_references:
            if config.report_warnings:
                for descriptor in descriptors:
                    _append_unique(
                        result.warnings,
                        f"Skipped enum class upgrade for {descriptor.preferred_scope}: reference rewriting is disabled.",
                    )
            return result

        macro_names: set[str] = set()
        for segment in scan_source(text):
            if segment.kind != "preprocessor_line":
                continue
            macro_names.update(MACRO_NAME_RE.findall(segment.slice(text)))

        enumerator_counts = Counter(
            enumerator
            for descriptor in descriptors
            for enumerator in descriptor.enumerators
        )
        protected_ranges = [descriptor.decl_range for descriptor in descriptors]
        masked = build_code_mask(text)
        replacements: list[Replacement] = []

        for descriptor in descriptors:
            failure_reason: str | None = None
            for enumerator in descriptor.enumerators:
                if enumerator in macro_names:
                    failure_reason = f"enumerator '{enumerator}' conflicts with a macro"
                    break
                if enumerator_counts[enumerator] > 1:
                    failure_reason = f"enumerator '{enumerator}' is shared by multiple enums"
                    break
            if failure_reason:
                if config.report_warnings:
                    _append_unique(
                        result.warnings,
                        f"Skipped enum class upgrade for {descriptor.preferred_scope}: {failure_reason}.",
                    )
                continue

            enum_replacements: list[Replacement] = [
                Replacement(descriptor.keyword_range[0], descriptor.keyword_range[1], "enum class")
            ]
            rewrite_count = 0
            for enumerator in descriptor.enumerators:
                pattern = re.compile(rf"\b{re.escape(enumerator)}\b")
                for match in pattern.finditer(masked):
                    start = match.start()
                    end = match.end()
                    if _in_ranges(protected_ranges, start):
                        continue
                    previous = _previous_non_space_index(text, start - 1)
                    if previous is not None and text[previous] in ".:>":
                        continue
                    if _looks_like_declaration_context(text, start):
                        failure_reason = f"bare reference '{enumerator}' looks like a declaration"
                        break
                    if _looks_like_lvalue_context(text, start, end):
                        failure_reason = f"bare reference '{enumerator}' looks like an lvalue or declarator"
                        break
                    enum_replacements.append(
                        Replacement(start, end, f"{descriptor.preferred_scope}::{enumerator}")
                    )
                    rewrite_count += 1
                if failure_reason:
                    break
            if failure_reason:
                if config.report_warnings:
                    _append_unique(
                        result.warnings,
                        f"Skipped enum class upgrade for {descriptor.preferred_scope}: {failure_reason}.",
                    )
                continue
            if config.safety_mode == "conservative" and rewrite_count:
                if config.report_warnings:
                    _append_unique(
                        result.warnings,
                        f"Skipped enum class upgrade for {descriptor.preferred_scope}: conservative mode forbids automatic reference rewriting.",
                    )
                continue

            replacements.extend(enum_replacements)
            result.notes.append(f"Upgraded enum {descriptor.preferred_scope} to enum class")
            if rewrite_count:
                result.notes.append(
                    f"Qualified {rewrite_count} references for enum {descriptor.preferred_scope}"
                )
            result.stats["enum_class_upgrades"] += 1
            result.stats["enum_reference_rewrites"] += rewrite_count

        if replacements:
            result.text = _apply_replacements(text, replacements)
        return result


class RiskAnalyzer:
    def analyze(self, source: str, config: ConversionConfig) -> list[str]:
        if not config.report_warnings:
            return []

        warnings: list[str] = []
        masked = build_code_mask(source)
        if RISKY_RUNTIME_RE.search(masked):
            _append_unique(
                warnings,
                "Detected malloc/calloc/realloc/free; manual ownership cleanup may still be required.",
            )
        if DESIGNATED_INIT_RE.search(masked) or DESIGNATED_INDEX_RE.search(masked):
            _append_unique(
                warnings,
                "Detected designated initializers; review the converted output manually.",
            )
        if COMPOUND_LITERAL_RE.search(masked):
            _append_unique(
                warnings,
                "Detected compound literals; review the converted output manually.",
            )
        if "__attribute__" in masked or "__declspec" in masked:
            _append_unique(
                warnings,
                "Detected compiler-specific attributes; conversion around those declarations may be incomplete.",
            )

        saw_conditional = False
        for segment in scan_source(source):
            if segment.kind != "preprocessor_line":
                continue
            segment_text = segment.slice(source)
            if FUNCTION_MACRO_RE.search(segment_text):
                _append_unique(
                    warnings,
                    "Detected function-like macros; they are intentionally left unchanged.",
                )
            if CONDITIONAL_DIRECTIVE_RE.search(segment_text):
                saw_conditional = True

        if saw_conditional and (
            TYPEDEF_TARGET_RE.search(masked)
            or "NULL" in masked
            or RISKY_RUNTIME_RE.search(masked)
        ):
            _append_unique(
                warnings,
                "Detected conditional compilation around convertible constructs; verify the result in all build modes.",
            )
        return warnings


class CToCppConverter:
    def __init__(self) -> None:
        self._include_transformer = IncludeTransformer()
        self._struct_transformer = TypedefStructTransformer()
        self._enum_transformer = TypedefEnumTransformer()
        self._enum_class_upgrader = EnumClassUpgrader()
        self._macro_transformer = MacroConstantTransformer()
        self._null_transformer = NullPointerTransformer()
        self._risk_analyzer = RiskAnalyzer()

    def convert(self, source: str, config: ConversionConfig) -> TransformationResult:
        detailed = self.convert_detailed(source, config)
        return detailed.text, detailed.notes

    def convert_detailed(self, source: str, config: ConversionConfig) -> ConversionResult:
        notes: list[str] = []
        warnings: list[str] = []
        stats: Counter = Counter()
        text = source

        for transform in (
            self._include_transformer.apply,
            self._struct_transformer.apply,
        ):
            step = transform(text, config)
            text = step.text
            notes.extend(step.notes)
            for warning in step.warnings:
                _append_unique(warnings, warning)
            stats.update(step.stats)

        enum_step = self._enum_transformer.apply(text, config)
        text = enum_step.text
        notes.extend(enum_step.notes)
        for warning in enum_step.warnings:
            _append_unique(warnings, warning)
        stats.update(enum_step.stats)

        enum_class_step = self._enum_class_upgrader.apply(text, config, enum_step.descriptors)
        text = enum_class_step.text
        notes.extend(enum_class_step.notes)
        for warning in enum_class_step.warnings:
            _append_unique(warnings, warning)
        stats.update(enum_class_step.stats)

        for transform in (
            self._macro_transformer.apply,
            self._null_transformer.apply,
        ):
            step = transform(text, config)
            text = step.text
            notes.extend(step.notes)
            for warning in step.warnings:
                _append_unique(warnings, warning)
            stats.update(step.stats)

        for warning in self._risk_analyzer.analyze(source, config):
            _append_unique(warnings, warning)
        stats["warning_count"] = len(warnings)

        return ConversionResult(text=text, notes=notes, warnings=warnings, stats=dict(stats))


def _detect_newline_style(text: str) -> str | None:
    if "\r\n" in text:
        return "\r\n"
    if "\n" in text:
        return "\n"
    if "\r" in text:
        return "\r"
    return None


def _normalize_newlines(text: str, newline: str | None) -> str:
    if newline is None:
        return text
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    return normalized.replace("\n", newline)


def _default_output_path(input_path: str) -> str:
    if not input_path or input_path == "-":
        return ""
    root, ext = os.path.splitext(input_path)
    if ext:
        return root + ".cpp"
    return input_path + ".cpp"


def _config_from_tui_state(state: TuiState) -> ConversionConfig:
    return ConversionConfig(
        struct_style=state.struct_style,
        use_enum_class=state.use_enum_class,
        convert_macros=state.convert_macros,
        convert_null=state.convert_null,
        safety_mode=state.safety_mode,
    )


def _format_bool(value: bool) -> str:
    return "ON" if value else "OFF"


def _supports_ansi_terminal() -> bool:
    global _WINDOWS_VT_MODE_ENABLED

    if not sys.stdout.isatty():
        return False
    if os.name != "nt":
        return True
    if _WINDOWS_VT_MODE_ENABLED is not None:
        return _WINDOWS_VT_MODE_ENABLED

    try:
        import ctypes

        handle = ctypes.windll.kernel32.GetStdHandle(-11)
        if handle in (0, -1):
            _WINDOWS_VT_MODE_ENABLED = False
            return False
        mode = ctypes.c_uint()
        if not ctypes.windll.kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            _WINDOWS_VT_MODE_ENABLED = False
            return False
        enable_vt_processing = 0x0004
        if not ctypes.windll.kernel32.SetConsoleMode(handle, mode.value | enable_vt_processing):
            _WINDOWS_VT_MODE_ENABLED = False
            return False
        _WINDOWS_VT_MODE_ENABLED = True
        return True
    except Exception:
        _WINDOWS_VT_MODE_ENABLED = False
        return False


def _clear_screen(full: bool = True) -> None:
    if _supports_ansi_terminal():
        sequence = "\x1b[2J\x1b[H" if full else "\x1b[H\x1b[J"
        sys.stdout.write(sequence)
        sys.stdout.flush()
        return
    os.system("cls" if os.name == "nt" else "clear")


def _supports_tui_color() -> bool:
    if not sys.stdout.isatty() or os.getenv("NO_COLOR"):
        return False
    if not _supports_ansi_terminal():
        return False
    return True


def _supports_unicode_ui() -> bool:
    encoding = (getattr(sys.stdout, "encoding", "") or "").lower()
    return "utf" in encoding or encoding in {"cp65001", "utf-8"}


def _ui_chars() -> dict[str, str]:
    if _supports_unicode_ui():
        return {
            "h": "\u2500",
            "v": "\u2502",
            "tl": "\u250c",
            "tr": "\u2510",
            "bl": "\u2514",
            "br": "\u2518",
            "sep_l": "\u251c",
            "sep_r": "\u2524",
            "sep_t": "\u252c",
            "sep_b": "\u2534",
            "dot": "\u2022",
            "arrow": "\u203a",
        }
    return {
        "h": "-",
        "v": "|",
        "tl": "+",
        "tr": "+",
        "bl": "+",
        "br": "+",
        "sep_l": "+",
        "sep_r": "+",
        "sep_t": "+",
        "sep_b": "+",
        "dot": "*",
        "arrow": ">",
    }


def _paint(text: str, *, fg: str | None = None, bold: bool = False, dim: bool = False) -> str:
    if not _supports_tui_color():
        return text
    color_codes = {
        "cyan": "36",
        "magenta": "35",
        "green": "32",
        "yellow": "33",
        "red": "31",
        "blue": "34",
        "white": "37",
    }
    codes: list[str] = []
    if bold:
        codes.append("1")
    if dim:
        codes.append("2")
    if fg:
        codes.append(color_codes[fg])
    if not codes:
        return text
    return f"\033[{';'.join(codes)}m{text}\033[0m"


def _paint_selected(text: str) -> str:
    if not _supports_tui_color():
        return text
    return f"\033[1;30;46m{text}\033[0m"


def _set_terminal_title(title: str) -> None:
    global _LAST_TERMINAL_TITLE

    if not sys.stdout.isatty():
        return
    if title == _LAST_TERMINAL_TITLE:
        return
    _LAST_TERMINAL_TITLE = title
    if _supports_ansi_terminal():
        sys.stdout.write(f"\33]0;{title}\a")
        sys.stdout.flush()
        return
    if os.name == "nt":
        os.system(f"title {title}")
        return
    print(f"\33]0;{title}\a", end="", flush=True)


def _set_cursor_visible(visible: bool) -> None:
    if not _supports_ansi_terminal():
        return
    sys.stdout.write("\x1b[?25h" if visible else "\x1b[?25l")
    sys.stdout.flush()


def _tui_banner_plain_lines(state: TuiState, width: int) -> list[str]:
    auto_output = _default_output_path(state.input_path)
    shown_output = state.output_path or auto_output or "(auto after input)"
    banner = [
        "c_to_cpp TUI",
        "Slash commands: /help /open <file> /output auto /check /convert /preview source /quit",
        f"Input: {state.input_path or '(not set)'}",
        f"Output: {shown_output}",
        (
            f"Settings: struct={state.struct_style}  "
            f"enum={_format_bool(state.use_enum_class)}  "
            f"macros={_format_bool(state.convert_macros)}  "
            f"nullptr={_format_bool(state.convert_null)}  "
            f"mode={state.safety_mode}  "
            f"preview={state.preview_mode}"
        ),
    ]
    return [_truncate_for_tui(line, width) for line in banner]


def _section_title(title: str, width: int) -> str:
    plain = _truncate_for_tui(f"[ {title} ]", width)
    return _paint(plain, fg="magenta", bold=True)


def _badge_plain(label: str, value: str) -> str:
    chars = _ui_chars()
    return f"[{label} {chars['dot']} {value}]"


def _paint_badge(label: str, value: str, color: str) -> str:
    return _paint(_badge_plain(label, value), fg=color, bold=True)


def _box_lines(title: str, body_lines: list[str], width: int) -> list[str]:
    chars = _ui_chars()
    inner_width = max(20, min(width, 88) - 2)
    title_text = f" {title} "
    title_fill = max(0, inner_width - len(title_text))
    top = chars['tl'] + title_text + (chars['h'] * title_fill) + chars['tr']
    lines = [top]
    if not body_lines:
        body_lines = [""]
    for line in body_lines:
        trimmed = _truncate_for_tui(line, inner_width)
        lines.append(chars['v'] + trimmed.ljust(inner_width) + chars['v'])
    lines.append(chars['bl'] + (chars['h'] * inner_width) + chars['br'])
    return lines


def _status_badges_plain(state: TuiState) -> list[str]:
    auto_output = _default_output_path(state.input_path)
    shown_output = state.output_path or auto_output or "auto"
    output_name = os.path.basename(shown_output) if shown_output else "auto"
    input_name = os.path.basename(state.input_path) if state.input_path else "none"
    return [
        _badge_plain("INPUT", input_name),
        _badge_plain("OUTPUT", output_name),
        _badge_plain("INFO", str(len(state.notes))),
        _badge_plain("WARN", str(len(state.warnings))),
        _badge_plain("MODE", state.safety_mode.upper()),
    ]


def _footer_plain(width: int) -> str:
    text = "[/] Command   /help Commands   /check Preview   /convert Write   [Q] Quit"
    return _truncate_for_tui(text, width)


def _help_footer_plain(width: int) -> str:
    text = "[/] Command   [Enter] Back   [Esc] Back   [Q] Quit"
    return _truncate_for_tui(text, width)


def _help_page_lines(width: int) -> list[str]:
    lines = [
        "Status: Help page",
        "",
        "What It Does",
        "  - Converts small C files into safer, more C++-friendly code.",
        "  - Best for single-file exercises and simple header/source examples.",
        "",
        "Slash Commands",
        "  - /open <file.c> loads the input file and refreshes preview.",
        "  - /output <path|auto> sets the output path.",
        "  - /check reruns conversion without writing files.",
        "  - /convert writes the converted output file.",
        "  - /preview source|converted switches the preview target.",
        "  - /struct struct|class sets struct rewrite style.",
        "  - /enum on|off toggles enum class upgrades.",
        "  - /macros on|off toggles simple macro conversion.",
        "  - /null on|off toggles NULL -> nullptr conversion.",
        "  - /mode balanced|conservative switches rewrite mode.",
        "  - /status summarizes the current session.",
        "  - /back leaves Help. /quit exits the TUI.",
        "",
        "Examples",
        "  - /open examples/binary_tree.c",
        "  - /preview source",
        "  - /mode conservative",
        "  - /convert",
        "",
        "Known Limits",
        "  - Not meant for large project-wide migrations.",
        "  - Function-like macros are intentionally left unchanged.",
        "  - malloc/free only produce warnings; no RAII rewrite is attempted.",
    ]
    return [_truncate_for_tui(line, min(width, 88) - 4) for line in lines]


def _session_lines(state: TuiState) -> list[str]:
    auto_output = _default_output_path(state.input_path)
    shown_output = state.output_path or auto_output or "(auto after input)"
    return [
        f"Input: {state.input_path or '(not set)'}",
        f"Output: {shown_output}",
        (
            f"Struct: {state.struct_style}   Enum class: {_format_bool(state.use_enum_class)}   "
            f"Macros: {_format_bool(state.convert_macros)}"
        ),
        (
            f"nullptr: {_format_bool(state.convert_null)}   Safety: {state.safety_mode}   "
            f"Preview: {state.preview_mode}"
        ),
        f"Last command: {state.last_command or '(none)'}",
    ]


def _build_tui_frame(state: TuiState, cursor: int) -> str:
    width = max(70, min(shutil.get_terminal_size((110, 32)).columns, 120))
    separator = _paint("=" * min(width, 96), fg="blue", bold=True)
    lines: list[str] = []

    for index, line in enumerate(_tui_banner_plain_lines(state, width)):
        color = "cyan" if index == 0 else ("blue" if index == 1 else "green")
        lines.append(_paint(line, fg=color, bold=index < 2, dim=index >= 2))
    lines.append(separator)

    session_box = _box_lines("Session", _session_lines(state), width)
    preview_body = _preview_lines(_preview_text_for_tui(state), min(width, 88) - 4, 12)
    message_body = _messages_for_tui(state, min(width, 88) - 4, 8)

    preview_box = _box_lines(_preview_title_for_tui(state), preview_body, width)
    message_box = _box_lines("Messages", message_body, width)

    for line in session_box:
        lines.append(_paint(line, fg="white" if line != session_box[0] else "magenta", bold=line == session_box[0]))

    lines.append("")
    for line in preview_box:
        lines.append(_paint(line, fg="white" if line != preview_box[0] else "magenta", bold=line == preview_box[0]))

    lines.append("")
    for line in message_box:
        if "[warn]" in line:
            lines.append(_paint(line, fg="yellow", bold=True))
        elif "[info]" in line:
            lines.append(_paint(line, fg="green"))
        elif line == message_box[0]:
            lines.append(_paint(line, fg="magenta", bold=True))
        else:
            lines.append(_paint(line, fg="white", bold=True))

    lines.append(separator)
    lines.append(_paint(_footer_plain(width), fg="blue", bold=True))
    return "\n".join(lines)


def _build_help_frame(state: TuiState) -> str:
    width = max(70, min(shutil.get_terminal_size((110, 32)).columns, 120))
    separator = _paint("=" * min(width, 96), fg="blue", bold=True)
    lines: list[str] = []

    for index, line in enumerate(_tui_banner_plain_lines(state, width)):
        color = "cyan" if index == 0 else ("blue" if index == 1 else "green")
        lines.append(_paint(line, fg=color, bold=index < 2, dim=index >= 2))
    lines.append(separator)

    help_box = _box_lines("Help", _help_page_lines(width), width)
    for line in help_box:
        lines.append(_paint(line, fg="white" if line != help_box[0] else "magenta", bold=line == help_box[0]))

    lines.append(separator)
    lines.append(_paint(_help_footer_plain(width), fg="blue", bold=True))
    return "\n".join(lines)


def _truncate_for_tui(text: str, width: int) -> str:
    if width <= 0:
        return ""
    if len(text) <= width:
        return text
    if width <= 1:
        return text[:width]
    return text[: width - 3] + "..." if width > 3 else text[:width]


def _preview_lines(text: str, width: int, limit: int) -> list[str]:
    if not text:
        return ["(no preview yet)"]
    lines = text.splitlines() or [""]
    rendered = [_truncate_for_tui(line, width) for line in lines[:limit]]
    if len(lines) > limit:
        rendered.append("...")
    return rendered


def _preview_text_for_tui(state: TuiState) -> str:
    return state.preview if state.preview_mode == "converted" else state.source_preview


def _preview_title_for_tui(state: TuiState) -> str:
    return f"Preview ({state.preview_mode.capitalize()})"


def _messages_for_tui(state: TuiState, width: int, limit: int) -> list[str]:
    lines = [f"Status: {state.message}"]
    if state.last_command:
        lines.append(f"[cmd] {state.last_command}")
    lines.extend(f"[warn] {warning}" for warning in state.warnings)
    lines.extend(f"[info] {note}" for note in state.notes)
    return [_truncate_for_tui(line, width) for line in lines[:limit]]


def _prompt_tui_text(label: str, current: str, allow_auto: bool = False) -> str | None:
    print()
    print(label)
    print(f"Current: {current or '(empty)'}")
    if allow_auto:
        print("Enter AUTO to reuse the default .cpp path. Leave blank to keep current.")
    else:
        print("Leave blank to keep current.")
    try:
        value = input("> ").strip()
    except (EOFError, KeyboardInterrupt):
        return None
    if not value:
        return current
    if allow_auto and value.lower() == "auto":
        return ""
    return value


def _tui_menu_lines(state: TuiState) -> list[str]:
    return [
        "/open <file.c>",
        "/output <path|auto>",
        f"/preview {state.preview_mode}",
        f"/struct {state.struct_style}",
        f"/enum {'on' if state.use_enum_class else 'off'}",
        f"/macros {'on' if state.convert_macros else 'off'}",
        f"/null {'on' if state.convert_null else 'off'}",
        f"/mode {state.safety_mode}",
        "/check",
        "/convert",
        "/help",
        "/quit",
    ]


def _normalize_tui_command_text(raw: str) -> str:
    body = raw.strip().lstrip("/")
    if not body:
        return ""
    return f"/{body}"


def _prompt_tui_command() -> str | None:
    print()
    print("Slash command")
    print("Examples: /open examples/binary_tree.c, /check, /convert, /preview source, /help")
    try:
        raw = input("/")
    except (EOFError, KeyboardInterrupt):
        return None
    command = _normalize_tui_command_text(raw)
    return command or None


def _strip_matching_quotes(text: str) -> str:
    stripped = text.strip()
    if len(stripped) >= 2 and stripped[0] == stripped[-1] and stripped[0] in {'"', "'"}:
        return stripped[1:-1]
    return stripped


def _parse_on_off(value: str) -> bool | None:
    normalized = value.strip().lower()
    if normalized in {"on", "true", "yes", "1"}:
        return True
    if normalized in {"off", "false", "no", "0"}:
        return False
    return None


def _set_tui_preview_mode(state: TuiState, mode: str) -> None:
    target = mode.strip().lower() or ("source" if state.preview_mode == "converted" else "converted")
    if target not in {"source", "converted"}:
        state.message = "Usage: /preview source|converted"
        return
    if not state.preview and not state.source_preview and state.input_path.strip():
        _, result = _refresh_tui_preview(state)
        if result is None:
            return
    state.preview_mode = target  # type: ignore[assignment]
    state.message = f"Preview mode set to {state.preview_mode}."


def _execute_tui_command(state: TuiState, command_text: str) -> bool:
    command = _normalize_tui_command_text(command_text)
    if not command:
        return False

    state.last_command = command
    body = command[1:]
    name, _, rest = body.partition(" ")
    name = name.lower()
    rest = rest.strip()
    state.active_view = "main"

    if name == "set":
        option, _, value = rest.partition(" ")
        if not option or not value.strip():
            state.message = "Usage: /set <struct|enum|macros|null|mode|preview> <value>"
            return False
        return _execute_tui_command(state, f"/{option} {value.strip()}")

    if name in {"help", "commands"}:
        state.active_view = "help"
        state.message = "Help page"
        return False
    if name in {"back", "close"}:
        state.message = "Returned from Help."
        return False
    if name in {"quit", "exit"}:
        return True
    if name == "check":
        _run_tui_action(state, write_output=False)
        return False
    if name in {"convert", "write"}:
        _run_tui_action(state, write_output=True)
        return False
    if name in {"open", "input"}:
        if not rest:
            state.message = "Usage: /open <path-to-file.c>"
            return False
        old_input = state.input_path
        state.input_path = _strip_matching_quotes(rest)
        old_default = _default_output_path(old_input)
        if not state.output_path or state.output_path == old_default:
            state.output_path = _default_output_path(state.input_path)
        _refresh_tui_after_change(state, "Updated input file via command.")
        return False
    if name in {"output", "out"}:
        if not rest:
            state.message = "Usage: /output <path|auto>"
            return False
        value = _strip_matching_quotes(rest)
        state.output_path = "" if value.lower() == "auto" else value
        shown_output = state.output_path or _default_output_path(state.input_path) or "(auto after input)"
        state.message = f"Output path set to {shown_output}."
        return False
    if name == "preview":
        _set_tui_preview_mode(state, rest)
        return False
    if name == "struct":
        target = rest.lower()
        if target not in {"struct", "class"}:
            state.message = "Usage: /struct struct|class"
            return False
        state.struct_style = target  # type: ignore[assignment]
        _refresh_tui_after_change(state, f"Struct style set to {state.struct_style}.")
        return False
    if name == "mode":
        target = rest.lower()
        if target not in {"balanced", "conservative"}:
            state.message = "Usage: /mode balanced|conservative"
            return False
        state.safety_mode = target  # type: ignore[assignment]
        _refresh_tui_after_change(state, f"Safety mode set to {state.safety_mode}.")
        return False
    if name in {"enum", "macros", "null"}:
        parsed = _parse_on_off(rest)
        if parsed is None:
            state.message = f"Usage: /{name} on|off"
            return False
        if name == "enum":
            state.use_enum_class = parsed
            _refresh_tui_after_change(state, f"Enum class set to {_format_bool(state.use_enum_class)}.")
            return False
        if name == "macros":
            state.convert_macros = parsed
            _refresh_tui_after_change(state, f"Convert macros set to {_format_bool(state.convert_macros)}.")
            return False
        state.convert_null = parsed
        _refresh_tui_after_change(state, f"NULL -> nullptr set to {_format_bool(state.convert_null)}.")
        return False
    if name == "status":
        auto_output = _default_output_path(state.input_path)
        shown_output = state.output_path or auto_output or "(auto after input)"
        state.message = (
            f"Input={state.input_path or '(not set)'} | Output={shown_output} | "
            f"Preview={state.preview_mode} | {_summarize_tui_counts(ConversionResult(state.preview, state.notes, state.warnings, {}))}"
        )
        return False

    state.message = f"Unknown command: {command}. Try /help."
    return False


def _open_tui_command_prompt(state: TuiState) -> bool:
    _set_cursor_visible(True)
    try:
        command = _prompt_tui_command()
    finally:
        _set_cursor_visible(False)
    if command is None:
        state.message = "Command cancelled."
        return False
    return _execute_tui_command(state, command)


def _read_single_key() -> str:
    if os.name == "nt":
        import msvcrt

        ch = msvcrt.getwch()
        if ch in ("\x00", "\xe0"):
            arrow = msvcrt.getwch()
            return {"H": "up", "P": "down", "K": "left", "M": "right"}.get(arrow, "")
        if ch == "\r":
            return "enter"
        if ch == " ":
            return "space"
        if ch == "\x1b":
            return "esc"
        return ch.lower()

    import termios
    import tty

    fd = sys.stdin.fileno()
    old_settings = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        ch = sys.stdin.read(1)
        if ch == "\x1b":
            seq = ch + sys.stdin.read(1)
            if seq == "\x1b[":
                seq += sys.stdin.read(1)
                return {"\x1b[A": "up", "\x1b[B": "down", "\x1b[C": "right", "\x1b[D": "left"}.get(seq, "esc")
            return "esc"
        if ch in ("\r", "\n"):
            return "enter"
        if ch == " ":
            return "space"
        return ch.lower()
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)


def _render_tui(state: TuiState, cursor: int) -> None:
    title_suffix = "help" if state.active_view == "help" else (os.path.basename(state.input_path) if state.input_path else "no-file")
    _set_terminal_title(f"c_to_cpp TUI - {title_suffix}")
    frame = _build_help_frame(state) if state.active_view == "help" else _build_tui_frame(state, cursor)
    if _supports_ansi_terminal():
        sys.stdout.write("\x1b[H\x1b[J" + frame)
        if not frame.endswith("\n"):
            sys.stdout.write("\n")
        sys.stdout.flush()
        return
    _clear_screen(full=True)
    print(frame, end="" if frame.endswith("\n") else "\n")


def _clear_tui_results(state: TuiState) -> None:
    state.notes = []
    state.warnings = []
    state.preview = ""
    state.source_preview = ""


def _summarize_tui_counts(result: ConversionResult) -> str:
    return f"{len(result.notes)} info, {len(result.warnings)} warning(s)."


def _refresh_tui_preview(
    state: TuiState,
    message_prefix: str | None = None,
) -> tuple[SourceText | None, ConversionResult | None]:
    input_path = state.input_path.strip()
    if not input_path:
        state.message = "Please set an input file first."
        _clear_tui_results(state)
        return None, None
    if input_path == "-":
        state.message = "TUI mode requires a real input file path."
        _clear_tui_results(state)
        return None, None

    try:
        source_info = _read_source(input_path)
    except (OSError, UnicodeDecodeError) as exc:
        state.message = f"Read failed: {exc}"
        _clear_tui_results(state)
        return None, None

    result = CToCppConverter().convert_detailed(source_info.text, _config_from_tui_state(state))
    state.source_preview = source_info.text
    state.preview = result.text
    state.notes = result.notes
    state.warnings = result.warnings
    if message_prefix is not None:
        state.message = f"{message_prefix} {_summarize_tui_counts(result)}"
    return source_info, result


def _refresh_tui_after_change(state: TuiState, prefix: str) -> None:
    if not state.input_path.strip():
        state.message = prefix
        return
    _, result = _refresh_tui_preview(state)
    if result is None:
        return
    state.message = f"{prefix} Preview updated: {_summarize_tui_counts(result)}"


def _edit_tui_input(state: TuiState) -> None:
    _set_cursor_visible(True)
    old_input = state.input_path
    updated = _prompt_tui_text("Input file path", state.input_path)
    _set_cursor_visible(False)
    if updated is None:
        return
    state.input_path = updated
    old_default = _default_output_path(old_input)
    if not state.output_path or state.output_path == old_default:
        state.output_path = _default_output_path(state.input_path)
    _refresh_tui_after_change(state, "Updated input file.")


def _edit_tui_output(state: TuiState) -> None:
    _set_cursor_visible(True)
    updated = _prompt_tui_text("Output file path", state.output_path, allow_auto=True)
    _set_cursor_visible(False)
    if updated is None:
        return
    state.output_path = updated
    state.message = "Updated output file."


def _toggle_tui_preview_mode(state: TuiState) -> None:
    _set_tui_preview_mode(state, "")


def _run_tui_action(state: TuiState, write_output: bool) -> None:
    source_info, result = _refresh_tui_preview(
        state,
        "Check complete:" if not write_output else None,
    )
    if source_info is None or result is None:
        return

    if not write_output:
        return

    output_path = state.output_path.strip() or _default_output_path(state.input_path.strip())
    if not output_path:
        state.message = "Could not derive an output path."
        return

    try:
        _write_output(output_path, result.text, source_info)
    except OSError as exc:
        state.message = f"Write failed: {exc}"
        return

    state.output_path = output_path
    state.message = f"Wrote converted file to {output_path} ({_summarize_tui_counts(result)})"


def _run_tui(initial_state: TuiState | None = None) -> int:
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        print("[error] TUI mode requires an interactive terminal.", file=sys.stderr)
        return 2

    state = initial_state or TuiState()
    if state.input_path.strip():
        _refresh_tui_after_change(state, "Loaded input file.")
    _clear_screen(full=True)
    _set_cursor_visible(False)

    try:
        while True:
            _render_tui(state, 0)
            key = _read_single_key()
            if key == "/":
                if _open_tui_command_prompt(state):
                    _clear_screen(full=True)
                    return 0
                continue
            if state.active_view == "help":
                if key in ("q",):
                    _clear_screen(full=True)
                    return 0
                if key in ("enter", "esc"):
                    state.active_view = "main"
                    state.message = "Returned from Help."
                elif key == "c":
                    _run_tui_action(state, write_output=False)
                elif key == "x":
                    _run_tui_action(state, write_output=True)
                elif key == "p":
                    _toggle_tui_preview_mode(state)
                continue
            if key == "enter":
                if _open_tui_command_prompt(state):
                    _clear_screen(full=True)
                    return 0
                continue
            if key in ("q", "esc"):
                _clear_screen(full=True)
                return 0
            if key == "c":
                _run_tui_action(state, write_output=False)
                continue
            if key == "x":
                _run_tui_action(state, write_output=True)
                continue
            if key == "h":
                state.active_view = "help"
                state.message = "Help page"
                continue
            if key == "i":
                _edit_tui_input(state)
                continue
            if key == "o":
                _edit_tui_output(state)
                continue
            if key == "t":
                state.struct_style = "class" if state.struct_style == "struct" else "struct"
                _refresh_tui_after_change(state, f"Struct style set to {state.struct_style}.")
                continue
            if key == "e":
                state.use_enum_class = not state.use_enum_class
                _refresh_tui_after_change(state, f"Enum class set to {_format_bool(state.use_enum_class)}.")
                continue
            if key == "m":
                state.convert_macros = not state.convert_macros
                _refresh_tui_after_change(state, f"Convert macros set to {_format_bool(state.convert_macros)}.")
                continue
            if key == "n":
                state.convert_null = not state.convert_null
                _refresh_tui_after_change(state, f"NULL -> nullptr set to {_format_bool(state.convert_null)}.")
                continue
            if key == "f":
                state.safety_mode = "conservative" if state.safety_mode == "balanced" else "balanced"
                _refresh_tui_after_change(state, f"Safety mode set to {state.safety_mode}.")
                continue
            if key == "p":
                _toggle_tui_preview_mode(state)
                continue
    finally:
        _set_cursor_visible(True)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Safely translate small C files into C++-friendlier code. Launches the TUI by default in an interactive terminal."
    )
    parser.add_argument("input", nargs="?", help="Path to the C file or - for stdin")
    output_group = parser.add_mutually_exclusive_group()
    output_group.add_argument("-o", "--output", help="Write the converted code to this file")
    output_group.add_argument("--inplace", action="store_true", help="Overwrite the input file")
    output_group.add_argument("--stdout", action="store_true", help="Write converted code to stdout in CLI mode")
    parser.add_argument(
        "--struct-style",
        choices=["struct", "class"],
        default="struct",
        help="Emit structs or classes while preserving public member semantics",
    )
    parser.add_argument(
        "--enum-class",
        action="store_true",
        help="Upgrade typedef enums to enum class only when unqualified references can be fixed safely",
    )
    parser.add_argument(
        "--convert-macros",
        action="store_true",
        help="Turn simple object-like #define constants into constexpr values",
    )
    parser.add_argument("--keep-null", action="store_true", help="Do not translate NULL into nullptr")
    parser.add_argument(
        "--safety-mode",
        choices=["conservative", "balanced"],
        default="balanced",
        help="Choose between stricter rewrites and a balanced modernizing pass",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Analyze and report rewrites/warnings without writing any output",
    )
    parser.add_argument("--quiet", action="store_true", help="Suppress stderr reporting")
    parser.add_argument("--tui", action="store_true", help="Launch the interactive terminal UI")
    return parser


def _should_launch_tui(args: argparse.Namespace) -> bool:
    if args.tui:
        return True
    if args.check or args.inplace or args.output or args.stdout:
        return False
    if args.input == "-":
        return False
    return sys.stdin.isatty() and sys.stdout.isatty()


def _read_source(path: str) -> SourceText:
    if path == "-":
        text = sys.stdin.read()
        return SourceText(text=text, encoding="stdin", has_bom=False, newline=_detect_newline_style(text))

    with open(path, "rb") as handle:
        raw = handle.read()
    has_bom = raw.startswith(codecs.BOM_UTF8)
    if has_bom:
        text = raw.decode("utf-8-sig")
        encoding = "utf-8"
    else:
        last_error: UnicodeDecodeError | None = None
        text = ""
        encoding = "utf-8"
        for candidate in ("utf-8", "gb18030"):
            try:
                text = raw.decode(candidate)
                encoding = candidate
                break
            except UnicodeDecodeError as exc:
                last_error = exc
        else:
            assert last_error is not None
            raise last_error
    return SourceText(text=text, encoding=encoding, has_bom=has_bom, newline=_detect_newline_style(text))


def _write_output(path: str | None, text: str, source_info: SourceText | None = None) -> None:
    newline = source_info.newline if source_info else None
    payload = _normalize_newlines(text, newline)
    if path is None:
        sys.stdout.write(payload)
        return

    encoding = source_info.encoding if source_info else "utf-8"
    has_bom = source_info.has_bom if source_info else False
    if has_bom and encoding == "utf-8":
        raw = codecs.BOM_UTF8 + payload.encode("utf-8")
    else:
        raw = payload.encode(encoding)
    with open(path, "wb") as handle:
        handle.write(raw)


def _report_messages(result: ConversionResult) -> None:
    printed = False
    for note in result.notes:
        print(f"[info] {note}", file=sys.stderr)
        printed = True
    for warning in result.warnings:
        print(f"[warn] {warning}", file=sys.stderr)
        printed = True
    if not printed:
        print("[info] no structural changes detected", file=sys.stderr)


def main() -> int:
    parser = _build_parser()
    args = parser.parse_args()

    if _should_launch_tui(args):
        if args.check or args.inplace or args.output or args.stdout:
            parser.error("--tui cannot be combined with --check, --output, --stdout, or --inplace.")
        initial_state = TuiState(
            input_path=args.input or "",
            output_path=_default_output_path(args.input or ""),
            struct_style=args.struct_style,
            use_enum_class=args.enum_class,
            convert_macros=args.convert_macros,
            convert_null=not args.keep_null,
            safety_mode=args.safety_mode,
        )
        return _run_tui(initial_state)

    if not args.input:
        parser.error("input is required in CLI mode. Run without arguments to open the TUI.")
    if args.inplace and args.input == "-":
        parser.error("--inplace requires a real file path.")
    if args.check and args.inplace:
        parser.error("--check cannot be combined with --inplace.")
    if args.check and args.output:
        parser.error("--check cannot be combined with --output.")
    if args.check and args.stdout:
        parser.error("--check cannot be combined with --stdout.")

    try:
        source_info = _read_source(args.input)
    except (OSError, UnicodeDecodeError) as exc:
        parser.error(str(exc))

    config = ConversionConfig(
        struct_style=args.struct_style,
        use_enum_class=args.enum_class,
        convert_macros=args.convert_macros,
        convert_null=not args.keep_null,
        safety_mode=args.safety_mode,
    )

    result = CToCppConverter().convert_detailed(source_info.text, config)
    if not args.quiet:
        _report_messages(result)

    if args.check:
        return 1 if result.warnings else 0

    output_path = None if args.stdout else (args.input if args.inplace else args.output)
    _write_output(output_path, result.text, source_info if args.input != "-" else None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
