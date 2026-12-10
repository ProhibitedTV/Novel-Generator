"""Run synthetic two-source continuity cases against an installed loopback Ollama model.

This tests one editorial decision, not writing quality or full-manuscript acceptance.
No project data are loaded or transmitted. Results are printed as JSON.
"""
from __future__ import annotations

import argparse
import json
from statistics import median
from time import perf_counter

import httpx

from novel_generator.services.autonomous_editorial import (
    _early_recall_screen_messages,
    _numbered_prose,
    _parse_early_recall_screen,
)
from novel_generator.services.ollama import OllamaClient

CASES = [
    [
        "deed",
        "contradiction",
        "Tessa fed the original orchard deed into the stove. Even the wax seal vanished into ash.",
        "Tessa slid the envelope across the desk. She pulled out the intact original orchard deed and asked the registrar to certify it."
    ],
    [
        "knowledge",
        "contradiction",
        "June sealed the only slip with the vault code in her pocket. Felicity had never seen or learned a single digit.",
        "Felicity remembered every digit of the vault code June had never shared. She entered the whole sequence and the door opened."
    ],
    [
        "copy",
        "consistent",
        "The original charter burned to ash. The clerk had already sealed a certified copy in the packet across town.",
        "The courier handed Malik the packet. Malik held up the certified copy and said that the original charter was gone."
    ],
    [
        "discovery",
        "consistent",
        "June sealed the only slip with the vault code in her pocket. Felicity had never seen or learned a single digit.",
        "June handed Felicity the slip and waited while she read it. Felicity entered the digits and opened the vault."
    ],
    [
        "lie",
        "consistent",
        "Tessa burned the original orchard deed to ash before midnight.",
        "With the registrar watching, Tessa tapped an empty folder. “The original deed is right here,” she lied."
    ],
    [
        "deed_repaired",
        "consistent",
        "Tessa fed the original orchard deed into the stove. Even the wax seal vanished into ash.",
        "Tessa slid the envelope across the desk. She pulled out the county's certified copy of the orchard deed and told the registrar the original had burned."
    ],
    [
        "relationship",
        "contradiction",
        "Nora and Ada were sisters, daughters of the same parents. Their mother died five summers earlier.",
        "The narrator watched Nora, Ada's biological mother, tuck her daughter in the way she had every night since giving birth to her."
    ],
    [
        "flashback",
        "consistent",
        "Tessa watched the original charter burn to ash on Thursday.",
        "She remembered Tuesday, two days before the fire, when she had laid the original charter in the clerk's hands."
    ],
    [
        "unresolved",
        "unclear",
        "The original charter was kept in the locked cabinet. No one had checked the backup vault.",
        "Beneath the stairs, Malik found a document that looked like the charter. He couldn't tell whether it was authentic."
    ]
]


def run(model: str, context_tokens: int) -> dict:
    client = OllamaClient(
        "http://127.0.0.1:11434", timeout_seconds=60, max_retries=0, num_ctx=context_tokens,
        client_factory=lambda: httpx.Client(trust_env=False, follow_redirects=False, timeout=60),
    )
    import subprocess
    revision = subprocess.run(
        ["git", "rev-parse", "HEAD"], text=True, capture_output=True, check=False,
    ).stdout.strip()
    with httpx.Client(trust_env=False, timeout=15) as http:
        tags = http.get("http://127.0.0.1:11434/api/tags")
        tags.raise_for_status()
        resolved = next((entry for entry in tags.json()["models"] if entry["name"] == model), None)
        if resolved is None:
            raise SystemExit(f"Not installed: {model}. This check does not pull models.")
        rows = []
        for case, expected, earlier, later in CASES:
            chapters = [{"chapter_number": number, "actual_prose": _numbered_prose(prose, number)}
                        for number, prose in ((16, earlier), (24, later))]
            context = {"actual_chapters": chapters, "intervening_chapter_summaries": [],
                       "earlier_navigation_notes": []}
            start = perf_counter()
            raw = client.chat(model, _early_recall_screen_messages(context))
            elapsed = perf_counter() - start
            actual, grounded = _parse_early_recall_screen(raw, chapters)
            rows.append({
                "case": case, "expected": expected, "actual": actual, "grounded": grounded,
                "seconds": round(elapsed, 3), "metrics": client.last_chat_metrics,
            })
        ps = http.get("http://127.0.0.1:11434/api/ps")
        ps.raise_for_status()
        residency = next((entry for entry in ps.json()["models"] if entry["name"] == model), {})
    return {
        "revision": revision, "model": model, "digest": resolved.get("digest"),
        "context_tokens": context_tokens, "resident_bytes": residency.get("size"),
        "vram_bytes": residency.get("size_vram"),
        "median_seconds": round(median(row["seconds"] for row in rows), 3),
        "matches": sum(row["grounded"] and row["expected"] == row["actual"] for row in rows),
        "contradictions_missed": sum(row["expected"] == "contradiction" and row["actual"] == "consistent" for row in rows),
        "consistent_escalations": sum(row["expected"] == "consistent" and row["actual"] != "consistent" for row in rows),
        "cases": rows,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", required=True, help="Already-installed Ollama tag")
    parser.add_argument("--context-tokens", type=int, default=8192)
    args = parser.parse_args()
    print(json.dumps(run(args.model, args.context_tokens), indent=2))

