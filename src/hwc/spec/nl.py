"""Optional NL -> Spec front-end. Output is always a *draft* that a human/automation must approve."""

from __future__ import annotations

import re

from pydantic import ValidationError

from ..core.plugin import HardwareDomainPlugin
from ..errors import FormatError, SpecError
from ..llm.base import ChatMessage, LLMClient
from ..llm.extract import extract_code
from .base import SpecBase
from .loader import format_validation_error, load_yaml


def draft_spec(
    llm: LLMClient, plugin: HardwareDomainPlugin, text: str, *, max_repairs: int = 3
) -> SpecBase:
    msgs = [
        ChatMessage(role="system", content=plugin.spec_authoring_guide()),
        ChatMessage(
            role="user",
            content=f"Requirements:\n{text}\n\nReply with one ```yaml block containing the "
            "complete spec and nothing else. Do not invent requirements that were not given; "
            "when something is unspecified, choose the simplest reasonable value.",
        ),
    ]
    last = ""
    for _ in range(max_repairs + 1):
        reply = llm.complete(msgs).text
        try:
            raw = extract_code(reply, ("yaml", "yml"), re.compile(r"^\s*name\s*:", re.M))
            data = load_yaml(raw)
            if not isinstance(data, dict):
                raise SpecError("top level must be a mapping")
            data["domain"] = plugin.name
            data["meta"] = {"status": "draft", "source": "nl", "nl_prompt": text}
            return plugin.spec_model.model_validate(data)
        except ValidationError as e:
            last = format_validation_error(e)
        except (FormatError, SpecError) as e:
            last = str(e)
        msgs += [
            ChatMessage(role="assistant", content=reply),
            ChatMessage(
                role="user",
                content=f"The spec was rejected:\n{last}\nReturn a corrected, complete YAML spec.",
            ),
        ]
    raise SpecError(f"could not produce a valid draft spec: {last}")