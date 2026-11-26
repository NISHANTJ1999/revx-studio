"""Summarized persistent editorial memory across 365 production days."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Optional

from revx.constants import EDITORIAL_MEMORY_FILE
from revx.models import EditorialMemory, EditPlan

logger = logging.getLogger("revx.agent.memory")

MAX_HOOK_HISTORY = 14
MAX_CORRECTIONS = 20


class EditorialMemoryManager:
    """Stores compact, summarized creative memory — never full historical logs."""

    def __init__(self, memory_path: Optional[Path] = None):
        self.memory_path = memory_path or EDITORIAL_MEMORY_FILE

    def load(self) -> EditorialMemory:
        """Load persisted editorial memory or return defaults."""
        if not self.memory_path.exists():
            return EditorialMemory()
        try:
            data = json.loads(self.memory_path.read_text(encoding="utf-8"))
            return EditorialMemory.model_validate(data)
        except Exception as exc:
            logger.warning("Corrupt editorial memory ignored (%s): %s", self.memory_path, exc)
            return EditorialMemory()

    def save(self, memory: EditorialMemory) -> None:
        """Atomically persist editorial memory."""
        self.memory_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.memory_path.with_suffix(".json.tmp")
        tmp.write_text(memory.model_dump_json(indent=2), encoding="utf-8")
        os.replace(tmp, self.memory_path)

    def record_plan(self, plan: EditPlan) -> EditorialMemory:
        """Update summarized memory after a valid edit plan is accepted."""
        memory = self.load()

        # Keep rolling window of recent opening hooks so days don't repeat formulas
        hooks = [h for h in memory.previous_hooks if h.get("day_id") != plan.day_id]
        hooks.append({
            "day_id": plan.day_id,
            "hook_style": plan.opening_hook_style,
            "opening_title": plan.title_configuration.opening_title,
        })
        memory.previous_hooks = hooks[-MAX_HOOK_HISTORY:]

        # Track approved music styles used
        for cue in plan.music_selection.cues:
            if cue.style_tag and cue.style_tag not in memory.approved_music_styles:
                memory.approved_music_styles.append(cue.style_tag)
        memory.approved_music_styles = memory.approved_music_styles[-12:]

        # Update color baseline subtly
        memory.color_preferences = {
            "contrast": plan.color_configuration.contrast,
            "saturation": plan.color_configuration.saturation,
        }
        memory.days_planned = max(memory.days_planned + 1, len(memory.previous_hooks))
        self.save(memory)
        return memory

    def add_user_correction(self, correction: str) -> EditorialMemory:
        """Persist a concise user editorial preference correction."""
        memory = self.load()
        clean = correction.strip()
        if clean and clean not in memory.user_corrections:
            memory.user_corrections.append(clean)
            memory.user_corrections = memory.user_corrections[-MAX_CORRECTIONS:]
            self.save(memory)
        return memory
