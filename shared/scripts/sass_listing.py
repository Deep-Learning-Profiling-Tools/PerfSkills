"""Parse one disassembled function at a time. Counts describe static instruction sites."""

import re

_FUNCTION = re.compile(r"^\s*Function\s*:\s*(\S+)\s*$", re.M)
_INSTRUCTION = re.compile(r"^\s*/\*([0-9A-Fa-f]+)\*/\s*((?:@!?\S+\s+)?([A-Z][A-Z0-9.]*)\b.*?);", re.M)


def parse_block(block):
    return [{"pc": m[1], "text": m[2], "opcode": m[3].split(".", 1)[0]}
                    for m in _INSTRUCTION.finditer(block)]


def decode_listing(listing, symbol):
    headers = list(_FUNCTION.finditer(listing))
    blocks = [listing[h.end():headers[i+1].start() if i+1 < len(headers) else len(listing)]
              for i, h in enumerate(headers) if h[1] == symbol]
    # The same symbol can be present in more than one separately linked cubin.
    if len(blocks) != 1:
        raise ValueError("SASS did not resolve to one device-function image")
    instructions = parse_block(blocks[0])
    if not instructions:
        raise ValueError("no SASS instructions for the selected image")
    return instructions
