"""Run in memU's venv: print memU's own segment texts for fixed cases as JSON (tests/fixtures/memu_segments.json)."""
import json
from memu.app.agentic import AgenticMixin

CASES = [
    ("memory", "fruit", "Favourite fruit", "Persimmon."),
    ("memory", "multi", "Several lines", "# Heading\n\nLine one.\n  Line two.  \n#tag line\nLine one.\n\n## Sub\nLast"),
    ("memory", "setext", "Setext heading", "Title\n=======\nBody text"),
    ("memory", "padded", "  padded description  ", "\n\n  only line  \n\n"),
    ("skill", "orca-fleet", "How to run the Orca fleet", "# Steps\n1. Plan\n2. Review"),
    ("skill", "padded-skill", "  spaced  ", "body"),
]
out = []
for track, name, description, content in CASES:
    segments = AgenticMixin._commit_segment_texts_for_file(name=name, description=description.strip(), content=content.strip(), file_track=track)
    out.append({"track": track, "name": name, "description": description, "content": content, "segments": segments})
print(json.dumps(out, indent=2, ensure_ascii=False))
