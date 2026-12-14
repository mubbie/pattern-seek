# Pattern-Seek

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)

A command-line utility for searching text files using pattern recognition. Pattern-Seek helps you find specific types of data like emails, GUIDs, dates, URLs, and IP addresses within your files.

As the project evolves, I'll add more features, improve the code, tests, and documentation.

## Supported files

Search plain text files, including CSV, logs, source code and Markdown. Each
line is searched as text; CSV fields are not parsed individually. Files are
streamed in bounded memory rather than read wholly into RAM. Non-regular files
(such as FIFOs and devices) are skipped automatically during directory walks and
rejected if passed directly, and binary files are skipped with a one-line notice
on `stderr`. UTF-8, UTF-16, UTF-32 and Latin-1 encodings are supported; if an
ASCII-prefixed file encounters invalid UTF-8 bytes later in the stream,
Pattern-Seek falls back to Latin-1 for the remainder of the file (with a notice
on `stderr`) and tolerates stray NUL or corrupt bytes without aborting the
search. Convert PDFs, Word documents and spreadsheets to text before searching.
Directory searches recurse into subdirectories without following directory
symlinks, and unreadable files or directories are reported as errors rather than
silently ignored.

## Features

- **Pattern-based search**: Find various data types using regex patterns
  - GUID/UUID
  - Email addresses
  - Dates (multiple formats)
  - URLs
  - IP addresses (IPv4 and IPv6)
- **Regular text search**: Find any text string with customizable options
  - Case-sensitive matching
  - Whole word matching
- **Multi-file/directory search**: Search across individual files, multiple files, directories, recursive `**` glob patterns, or parallel worker processes (`-j` / `--workers`)
- **Context display**: Show surrounding lines for each match
- **Colored output**: Highlight matches with color coding
- **Flexible CLI**: User-friendly command-line interface

## Installation

### Prerequisites

- Python 3.10 or higher

### Install from source

```bash
# Clone the repository
git clone https://github.com/mubbie/pattern-seek.git
cd pattern-seek

# Create a virtual environment (optional but recommended)
python -m venv venv
source venv/bin/activate  # On Windows: venv\Scripts\activate

# Install the package
pip install .

# Or install in editable mode for development
pip install -e .

# Or install as an isolated CLI tool with uv
uv tool install .
```

## Usage

```bash
# Basic usage: search all supported patterns in a file
pattern-seek filename.txt

# Search for specific pattern types
pattern-seek --pattern email --pattern url filename.txt

# Search for regular text
pattern-seek --pattern text --text "def" *.py

# Case-sensitive text search
pattern-seek --pattern text --text "Class" --case-sensitive src/*.py

# Whole word text search
pattern-seek --pattern text --text "import" --whole-word *.py

# Search with context lines
pattern-seek --pattern email --context 2 filename.txt

# Search multiple files
pattern-seek file1.txt file2.txt

# Search all Python files in current directory
pattern-seek *.py

# Search recursively with ** glob patterns
pattern-seek "**/*.txt"

# Search recursively in a directory
pattern-seek /path/to/directory/

# Search a large directory across 4 worker processes
pattern-seek -j 4 /path/to/directory/

# Show help
pattern-seek --help
```

In multi-file and directory searches, only files with matches or errors are
printed (per-file "No matches found" lines are omitted); if no file produces a
match or error, a single `No matches found.` line is printed and the command
exits with status `1`. Skipped binary files and runtime encoding fallbacks are
reported as one-line notices on `stderr`.

### Command-line Options

| Option | Short | Description |
|--------|-------|-------------|
| `--pattern` | `-p` | Pattern types to search for: email, guid, date, url, ip, text, all (default) |
| `--text` | `-t` | Text pattern to search for when using the "text" pattern type |
| `--case-sensitive` | `-c` | Make text search case-sensitive |
| `--whole-word` | `-w` | Match whole words only for text search |
| `--context` | `-C` | Number of context lines to include before and after matches |
| `--no-color` |  | Disable colored output |
| `--workers` | `-j` | Number of worker processes for multi-file searches (default: 1) |
| `--help` | `-h` | Show help message |

### Examples

#### Finding emails in a log file with context

```bash
pattern-seek --pattern email --context 2 application.log
```

#### Searching for GUIDs and IPs in all Python files

```bash
pattern-seek --pattern guid --pattern ip *.py
```

#### Searching for specific text in Python files

```bash
pattern-seek --pattern text --text "def main" *.py
```

#### Searching for whole words with case sensitivity

```bash
pattern-seek --pattern text --text "Class" --case-sensitive --whole-word src/*.py
```

#### Searching in a directory with multiple pattern types

```bash
pattern-seek --pattern url --pattern date /path/to/project/
```

## Development

```bash
# Install development dependencies
pip install -e ".[dev]"

# Run tests
pytest

# Run tests with coverage
pytest --cov=pattern_seek
```

## License

MIT

## Contributing

Contributions are welcome! Please open an issue or submit a pull request.

### Development Plan

You can see the development plan and features planned for future versions in the [plan.md](planning/plan.md) file.

### Change Log

Each version has its own dedicated change log file. You can see the change log for the latest released version in the [change-log/v0.1.0.md](./change-log/v0.1.0.md) file.

#### Changes in the next release

- Stream files in bounded memory (including classic Mac CR-only files and >4 MiB lines with capped context snippets and full after-context).
- Add parallel multi-file search via `-j` / `--workers` with prompt Ctrl-C and broken-pipe shutdown.
- Support recursive `**` glob patterns and report unreadable directories/files as errors instead of skipping them silently.
- Remove per-file "No matches found" noise in multi-file CLI output (printing a single `No matches found.` only when nothing matched).
- Improve encoding detection (UTF-8, UTF-16 with or without BOM including CJK, UTF-32, Latin-1 with late fallback on UTF-8 decode errors), keep searching past stray NUL bytes after initial text detection, and print one-line `stderr` notices when skipping binary files or falling back to Latin-1.
- Harden built-in regex patterns against ReDoS and improve precision for emails, URLs (preserving commas, pipes, balanced `()`/`[]`/`{}`, and dotted path initialisms while trimming trailing sentence punctuation), dates (ASCII digits), GUIDs, and IPv6 zone identifiers.

## Feedback

I'd love to hear from you! Please open an issue, submit a pull request, or contact me directly at [midoko.dev@gmail.com](mailto:midoko.dev@gmail.com).
