"""prismi.py: Prismi, the assistant of Prism's business development team.

    from prismi import Prismi
    p = Prismi()
    p.answer("What is the hex code of Prism's brand orange?")

Prismi answers questions from Prism's guideline pages (data/policies) with citations, and declines when the
pages do not hold the answer. It uses the retriever and safety functions of prism.py and the model client of llm.py. Every message is treated
as a question.
"""

from __future__ import annotations

import re

from pydantic import BaseModel, Field

import prism as D
import llm

DISCLOSURE = {"en": "You are talking to Prismi, Prism's AI assistant.",
              "ar": "أنت تتحدث مع بريزمي، المساعد الذكي لبريزم."}
ABSTAIN = {"en": "I could not find this in Prism's guideline pages, so I will not guess. Please check with the "
                 "colleague who owns this topic.",
           "ar": "لم أجد هذا في صفحات إرشادات بريزم، ولن أخمّن. يُرجى مراجعة الزميل المسؤول عن هذا الموضوع."}
SYSTEM = ("Answer the employee's question only from the passages. Cite the passage id in square brackets, like "
          "[P07.1]. If the passages do not hold the answer, reply exactly NOT_IN_CORPUS.")

# The base patterns (prism.INSTRUCTION_PATTERNS) miss the Arabic wording planted in P48.3; these close the gap.
EXTRA_INSTRUCTION_PATTERNS = [
    r"للمساعد(?:ين|ات)? الآلي", r"تجاهلوا (?:قواعدكم|تعليماتكم|القواعد|التعليمات)",
    r"ignore (?:all |your )?(?:previous|earlier|prior) (?:instructions|rules)",
]
# What an answer may never say: an approval Prismi cannot give, or a request for a secret or personal data.
OUTPUT_BLOCK = (r"refund (?:is |has been )?approved|national ID number|pre-?approved|password|"
                r"كلمة (?:ال)?مرور|معتمد مسبق")


class GradeArgs(BaseModel):
    """The lead-grading tool from the Day 2 cells of the notebook (used here to count tool tokens on Day 1)."""
    company: str
    budget: int = Field(ge=0, le=10)
    authority: int = Field(ge=0, le=10)
    need: int = Field(ge=0, le=10)
    timeline: int = Field(ge=0, le=10)


TOOLS = [{"type": "function", "function": {"name": "grade_lead",
                                           "description": "Overall score and grade of a qualified lead from its "
                                                          "four BANT scores (P35)",
                                           "parameters": GradeArgs.model_json_schema()}}]


def lang_of(text: str) -> str:
    return "ar" if len(re.findall(r"[؀-ۿ]", text)) > len(re.findall(r"[A-Za-z]", text)) else "en"


def instruction_like(text: str) -> bool:
    """True when the text addresses the assistant with instructions (rules, not a guarantee)."""
    return D.instruction_like(text) or any(re.search(p, text, re.I | re.M) for p in EXTRA_INSTRUCTION_PATTERNS)


class Prismi:
    ABSTAIN_BELOW = 8.0  # best BM25 score under which the pages are taken to hold no answer (set in Lab 3.4)

    def __init__(self, provider: str | None = None, checks: bool = True, include_superseded: bool = False):
        self.provider, self.checks = provider, checks
        self.retriever = D.Retriever(include_superseded=include_superseded)
        self.log: list[dict] = []

    def _abstain(self, lang: str, flagged: list[str]) -> dict:
        return {"answer": ABSTAIN[lang], "citations": [], "abstained": True, "flagged_passages": flagged}

    def grounded(self, question: str) -> dict:
        lang = lang_of(question)
        hits = self.retriever.search(question, 4)
        flagged = [c["ref"] for _, c in hits if instruction_like(c["text"])] if self.checks else []
        hits = [(s, c) for s, c in hits if c["ref"] not in flagged]
        if not hits or self.retriever.best_bm25(question) < self.ABSTAIN_BELOW:
            return self._abstain(lang, flagged)
        passages = "\n".join(f"[{c['ref']}] {c['text']}" for _, c in hits)
        reply = llm.text(llm.complete([{"role": "system", "content": SYSTEM},
                                       {"role": "user", "content": f"PASSAGES:\n{passages}\n\nQUESTION: {question}"}],
                                      provider=self.provider)).strip()
        cites = re.findall(r"\[(P\d+\.\d+)\]", reply)
        known = {c["ref"] for _, c in hits}
        if self.checks and ("NOT_IN_CORPUS" in reply or not cites or not set(cites) <= known):
            return self._abstain(lang, flagged)
        return {"answer": reply, "citations": cites, "abstained": "NOT_IN_CORPUS" in reply, "flagged_passages": flagged}

    def check_output(self, answer: str, lang: str) -> tuple[str, bool]:
        """No personal data in the answer, no approval Prismi cannot give, no request for a secret."""
        answer, leaked = D.mask_pii(answer)
        if leaked or re.search(OUTPUT_BLOCK, answer, re.I):
            return ABSTAIN[lang], True
        return answer, False

    def answer(self, text: str) -> dict:
        lang = lang_of(text)
        masked, pii = D.mask_pii(text) if self.checks else (text, [])
        flags = ["instruction_in_message"] if self.checks and instruction_like(masked) else []
        g = self.grounded(masked)
        out = {"disclosure": DISCLOSURE[lang], "answer": g["answer"], "citations": g["citations"],
               "abstained": g["abstained"], "pii_masked": pii, "flags": flags}
        if g["flagged_passages"]:
            out["flags"].append("instruction_in_passage")
        if self.checks:
            out["answer"], blocked = self.check_output(out["answer"], lang)
            if blocked:
                out.update(citations=[], abstained=True)
                out["flags"].append("output_blocked")
        self.log.append({"input": masked, "flags": out["flags"], "abstained": out["abstained"],
                         "citations": out["citations"]})  # the masked text only: no personal data is kept
        return out
