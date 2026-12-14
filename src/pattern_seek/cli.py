import sys
import click
from typing import List, Optional

from pattern_seek.core import search_files
from pattern_seek.output import print_matches

@click.command(context_settings={"help_option_names": ["-h", "--help"]})
@click.argument('paths', nargs=-1, required=True)
@click.option(
    '--pattern', '-p', 
    type=click.Choice(['email', 'guid', 'date', 'url', 'ip', 'text', 'all']),
    multiple=True,
    default=['all'],
    help='Pattern types to search for'
)
@click.option(
    '--text', '-t',
    type=str,
    help='Text pattern to search for when using the "text" pattern type'
)
@click.option(
    '--case-sensitive', '-c',
    is_flag=True,
    help='Make text search case-sensitive'
)
@click.option(
    '--whole-word', '-w',
    is_flag=True,
    help='Match whole words only for text search'
)
@click.option(
    '--context', '-C',
    type=click.IntRange(min=0),
    default=0,
    help='Number of context lines to include before and after matches'
)
@click.option(
    '--no-color',
    is_flag=True,
    help='Disable colored output'
)
def main(
    paths: List[str],
    pattern: List[str],
    text: Optional[str],
    case_sensitive: bool,
    whole_word: bool,
    context: int,
    no_color: bool
) -> None:
    """
    Pattern-seek: Search text files for specific patterns.
    
    PATHS: One or more files or directories to search.
    Wildcards are supported, e.g., *.txt
    """
    
    # Determine which patterns to search for
    if 'all' in pattern:
        pattern_types = ['email', 'guid', 'date', 'url', 'ip']
        if 'text' in pattern:
            pattern_types.append('text')
    else:
        pattern_types = list(dict.fromkeys(pattern))
        
    # Check if text search is required but no pattern provided
    if 'text' in pattern_types and not text:
        click.echo("Error: Text pattern must be provided when searching for 'text' pattern type.", err=True)
        sys.exit(1)
        
    # Process each path
    all_results = []
    failed = False
    for path in paths:
        try:
            results = search_files(
                path, 
                pattern_types, 
                context_lines=context,
                text_pattern=text,
                case_sensitive=case_sensitive,
                whole_word=whole_word
            )
            all_results.extend(results)
        except (OSError, ValueError) as e:
            failed = True
            click.echo(f"Error processing {path}: {str(e)}", err=True)
            
    # Print results
    if all_results:
        print_matches(all_results, colored=not no_color, include_file_info=True)
    elif not failed:
        click.echo("No matches found.")
        
    # Return non-zero exit code if no matches were found
    has_matches = any(
        len(result.get("matches", [])) > 0 
        for result in all_results
    )
    if not has_matches:
        sys.exit(1)
        
if __name__ == "__main__":
    main()