import sys
from typing import Dict, List, TextIO, Optional, Union
import colorama
from colorama import Fore, Style

# Initialize colorama
colorama.init()

# Color mapping for different pattern types
COLOR_MAP = {
    "email": Fore.BLUE,
    "guid": Fore.GREEN,
    "date": Fore.YELLOW,
    "url": Fore.MAGENTA,
    "ip": Fore.CYAN,
    "default": Fore.WHITE
}

def format_matches(
    matches: Union[List[Dict], List[Dict[str, Union[str, List[Dict]]]]],
    colored: bool = True,
    include_file_info: bool = False
) -> str:
    result = []
    reset = Style.RESET_ALL if colored else ""
    bright = Style.BRIGHT if colored else ""
    white = Fore.WHITE if colored else ""
    red = Fore.RED if colored else ""
    yellow = Fore.YELLOW if colored else ""
    
    # Check if we're dealing with file matches
    if include_file_info:
        for file_entry in matches:
            file_path = file_entry["file"]
            result.append(f"\n{white}{bright}File: {file_path}{reset}")
            
            if "error" in file_entry:
                result.append(f"  {red}Error: {file_entry['error']}{reset}")
                continue
                
            file_matches = file_entry["matches"]
            if not file_matches:
                result.append(f"  {yellow}No matches found{reset}")
                continue
                
            # Format matches for this file
            file_result = format_matches(file_matches, colored, include_file_info=False)
            
            # Indent all lines
            indented = "\n".join(f"  {line}" for line in file_result.splitlines())
            result.append(indented)
    else:
        # Format individual matches
        for match in matches:
            # Get match color based on type
            color = COLOR_MAP.get(match["type"], COLOR_MAP["default"]) if colored else ""
            
            # Add context before match if available
            if "context_before" in match:
                for i, line in enumerate(match["context_before"]):
                    context_line_num = match["line"] - len(match["context_before"]) + i
                    result.append(f"Line {context_line_num}: {line}")
            
            # Get the full line if available
            line_num = match["line"]
            match_text = match["match"]
            line_content = match.get("context_line", match_text)
            start = match.get("start", 0) if "context_line" in match else 0
            if not line_content.startswith(match_text, start):
                start = line_content.find(match_text)
            if start >= 0:
                end = start + len(match_text)
                highlighted = (
                    line_content[:start] + 
                    f"{color}{bright}{match_text}{reset}" +
                    line_content[end:]
                )
                result.append(f"Line {line_num}: {highlighted}")
            else:
                # If we can't find the match in the line, just show the line
                result.append(f"Line {line_num}: {line_content}")
            
            # Add context after match if available
            if "context_after" in match:
                for i, line in enumerate(match["context_after"]):
                    context_line_num = match["line"] + i + 1
                    result.append(f"Line {context_line_num}: {line}")
                    
            # Add a separator between matches
            result.append("")
    
    return "\n".join(result)

def print_matches(
    matches: Union[List[Dict], List[Dict[str, Union[str, List[Dict]]]]],
    colored: bool = True,
    include_file_info: bool = False,
    output: Optional[TextIO] = None
) -> None:
    """
    Print formatted search matches to the specified output.
    
    Args:
        matches: List of match dictionaries, or list of file match dictionaries
        colored: Whether to use ANSI color codes in the output
        include_file_info: Whether matches include file information
        output: Output stream to print to (default: sys.stdout)
    """
    
    formatted = format_matches(matches, colored, include_file_info)
    print(formatted, file=output)