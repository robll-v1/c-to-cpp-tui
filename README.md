# c-to-cpp-tui

A lightweight Python CLI/TUI tool for converting small C files into safer, more C++-friendly code.

## Features

- Safe code-region-aware rewrites for small C source files
- CLI mode for scripted conversions and checks
- TUI mode for interactive file selection and preview
- Warnings for risky constructs such as malloc/free and function-like macros
- Encoding preservation for UTF-8 BOM and gb18030 input files

## Supported Conversions

- Standard C header remapping such as `<stdio.h>` -> `<cstdio>`
- `NULL` -> `nullptr` in code regions only
- `typedef struct` rewrites
- `typedef enum` rewrites with guarded `enum class` upgrades
- Simple object-like macro constants to `constexpr auto`

## Known Limits

- Intended for small exercise-style C files, not large project migrations
- Function-like macros are intentionally left unchanged
- `malloc/free` only generate warnings; no RAII rewrite is attempted

## Quick Start

### Simplest Start

```bash
python c_to_cpp.py
```

That opens the TUI directly.

You can also preload a file:

```bash
python c_to_cpp.py examples/binary_tree.c
```

On Windows, you can run or double-click:

```bat
c_to_cpp_tui.bat
```

### CLI

```bash
python c_to_cpp.py examples/binary_tree.c --check
python c_to_cpp.py examples/binary_tree.c -o binary_tree.cpp
python c_to_cpp.py examples/binary_tree.c --stdout
```

### TUI

```bash
python c_to_cpp.py --tui examples/binary_tree.c
```

Inside the TUI, press `/` and run commands such as:

```text
/open examples/binary_tree.c
/check
/preview source
/convert
/help
```

Or on Windows:

```bat
c_to_cpp_tui.bat examples\binary_tree.c
```

## Example

The repository includes a binary tree example at `examples/binary_tree.c`.

## Tests

Run the full regression suite with:

```bash
python -m unittest tests.test_c_to_cpp -v
```

## License

MIT
