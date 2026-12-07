"""Generation prompt versions persisted in workflow snapshots."""

from typing import Literal

GenerationPromptVersion = Literal["1", "2"]
CURRENT_GENERATION_PROMPT_VERSION: GenerationPromptVersion = "2"
SUPPORTED_GENERATION_PROMPT_VERSIONS = frozenset({"1", "2"})
