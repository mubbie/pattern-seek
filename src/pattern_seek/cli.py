import io
import os
import sys
from typing import Optional, Tuple

import click

from pattern_seek.core import iter_search_files
from pattern_seek.output import format_file_entry


@click.command(context_settings={"help_option_names": ["-h", "--help"]})
@click.argument("paths", nargs=-1, required=True)
@click.option(
    "--pattern",
    "-p",
    type=click.Choice(["email", "guid", "date", "url", "ip", "text", "all"]),
    multiple=True,
    default=["all"],
    help="Pattern types to search for",
)
@click.option(
    "--text",
    "-t",
    type=str,
    help='Text pattern to search for when using the "text" pattern type',
)
@click.option(
    "--case-sensitive",
    "-c",
    is_flag=True,
    help="Make text search case-sensitive",
)
@click.option(
    "--whole-word",
    "-w",
    is_flag=True,
    help="Match whole words only for text search",
)
@click.option(
    "--context",
    "-C",
    type=click.IntRange(min=0),
    default=0,
    help="Number of context lines to include before and after matches",
)
@click.option(
    "--no-color",
    is_flag=True,
    help="Disable colored output",
)
@click.option(
    "--workers",
    "-j",
    type=click.IntRange(min=1),
    default=1,
    help="Number of worker processes for multi-file searches",
)
def main(
    paths: Tuple[str, ...],
    pattern: Tuple[str, ...],
    text: Optional[str],
    case_sensitive: bool,
    whole_word: bool,
    context: int,
    no_color: bool,
    workers: int,
) -> None:
    """
    Pattern-seek: Search text files for specific patterns.

    PATHS: One or more files or directories to search.
    Wildcards are supported, e.g., *.txt
    """
    # Determine which patterns to search for
    if "all" in pattern:
        pattern_types = ["email", "guid", "date", "url", "ip"]
        if "text" in pattern:
            pattern_types.append("text")
    else:
        pattern_types = list(dict.fromkeys(pattern))

    # Check if text search is required but no pattern provided
    if "text" in pattern_types and not text:
        click.echo(
            "Error: Text pattern must be provided when searching for 'text' "
            "pattern type.",
            err=True,
        )
        sys.exit(1)

    colored = not no_color
    has_matches = False
    failed = False

    try:
        for path in paths:
            try:
                for file_entry in iter_search_files(
                    path,
                    pattern_types,
                    context_lines=context,
                    text_pattern=text,
                    case_sensitive=case_sensitive,
                    whole_word=whole_word,
                    workers=workers,
                ):
                    if "error" in file_entry:
                        failed = True
                        click.echo(format_file_entry(file_entry, colored=colored))
                    elif file_entry.get("matches"):
                        has_matches = True
                        click.echo(format_file_entry(file_entry, colored=colored))
            except BrokenPipeError:
                raise
            except (OSError, ValueError) as exc:
                failed = True
                click.echo(f"Error processing {path}: {exc}", err=True)

        if not has_matches and not failed:
            click.echo("No matches found.")
        sys.stdout.flush()
    except BrokenPipeError:
        devnull = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(devnull, sys.stdout.fileno())
        except (OSError, ValueError, io.UnsupportedOperation):
            pass
        finally:
            os.close(devnull)
        sys.exit(0)
    except KeyboardInterrupt:
        sys.exit(130)

    if not has_matches:
        sys.exit(1)


if __name__ == "__main__":  # pragma: no cover
    main()
