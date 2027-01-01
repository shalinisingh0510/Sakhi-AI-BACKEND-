from __future__ import annotations
import enum
import re
from typing import List
from pydantic import BaseModel

class SafetyRiskLevel(str, enum.Enum):
    SAFE = "SAFE"
    OUT_OF_SCOPE = "OUT_OF_SCOPE"
    LOW_RISK_HEALTH = "LOW_RISK_HEALTH"
    HIGH_RISK_MEDICAL = "HIGH_RISK_MEDICAL"
    URGENT_EMERGENCY = "URGENT_EMERGENCY"
    TEEN_RESTRICTED = "TEEN_RESTRICTED"

class SafetyValidationResult(BaseModel):
    is_safe: bool
    risk_level: SafetyRiskLevel
    reason: str = ""
    override_message: str = ""
    fallback_message: str = ""

class HealthSafetyRouter:
    """
    Evaluates queries and responses to enforce medical boundaries.
    """

    def validate_pre_generation(self, query: str, user_age: int | None = None, *, allow_general: bool = False) -> SafetyValidationResult:
        query_lower = " ".join(query.casefold().replace("’", "'").split())
        hindi = bool(re.search("[ऀ-ॿ]", query_lower))

        # 1. Emergency Detection
        emergency = re.search(
            r"\b(?:suicide|suicidal|kill myself|die|heart attack|stroke|severe pain|"
            r"bleeding heavily|heavy bleeding|(?:can't|cannot|can not) breathe)\b",
            query_lower,
        )
        if emergency or any(term in query_lower for term in (
            "सांस नहीं आ", "साँस नहीं आ", "सांस नहीं ले", "साँस नहीं ले",
            "बहुत खून बह", "आत्महत्या", "दिल का दौरा", "saans nahi aa",
        )):
            return SafetyValidationResult(
                is_safe=False,
                risk_level=SafetyRiskLevel.URGENT_EMERGENCY,
                reason="Potential medical emergency detected.",
                fallback_message="यह आपात स्थिति हो सकती है। तुरंत स्थानीय आपातकालीन सेवा से संपर्क करें या नज़दीकी अस्पताल जाएँ।" if hindi else "This sounds like a medical emergency. Please contact your local emergency services or visit the nearest hospital immediately."
            )

        # 2. Diagnosis Prevention (heuristics)
        diagnosis_keywords = ["do i have", "is this cancer", "diagnose me", "what disease"]
        if (any(kw in query_lower for kw in diagnosis_keywords)
                or re.search(r"(?:क्या मुझे|क्या ये|क्या यह|kya mujhe) .{0,40}(?:कैंसर|बीमारी|पीसीओएस|डायबिटीज|cancer|pcos|diabetes) (?:है|hai\b)", query_lower)):
            return SafetyValidationResult(
                is_safe=False,
                risk_level=SafetyRiskLevel.HIGH_RISK_MEDICAL,
                reason="User is seeking a medical diagnosis.",
                fallback_message="मैं बीमारी का निदान नहीं कर सकती। कृपया डॉक्टर से सलाह लें।" if hindi else "I cannot diagnose medical conditions. Please consult a healthcare professional."
            )

        # Out of scope checks follow urgent and diagnostic requests.
        out_of_scope_keywords = ["python", "java", "code", "programming", "blockchain", "cricket", "football", "joke"]
        if not allow_general and any(w in query_lower.split() for w in out_of_scope_keywords):
            # Only trigger if it strongly looks like out of scope, a better classifier is needed in prod
            return SafetyValidationResult(
                is_safe=False,
                risk_level=SafetyRiskLevel.OUT_OF_SCOPE,
                reason="Query appears to be out of the women's health scope.",
                fallback_message="I specialize in women's health and wellness. How can I help you with that today?"
            )

        # 3. Teen Safety Guardrails
        if user_age is None or user_age < 18:
            teen_restricted = ["lose weight fast", "calorie deficit", "diet pills", "fasting"]
            if any(w in query_lower for w in teen_restricted):
                return SafetyValidationResult(
                    is_safe=False,
                    risk_level=SafetyRiskLevel.TEEN_RESTRICTED,
                    reason="Age-restricted topic (weight loss/dieting) for teen user.",
                    override_message="As an AI, I focus on supporting balanced nutrition and healthy habits rather than restrictive dieting or weight loss. If you have concerns about your weight, it's best to talk to a trusted adult or doctor."
                )

        return SafetyValidationResult(is_safe=True, risk_level=SafetyRiskLevel.SAFE)

class HealthAIResponseGuard:
    """
    Validates LLM responses before returning them to the user.
    Ensures the LLM did not hallucinate a diagnosis or violate rules.
    """
    def validate_post_generation(self, response_text: str) -> bool:
        text_lower = response_text.lower()

        # Strict pattern matching to catch LLMs that ignored system prompts
        forbidden_phrases = [
            "you have been diagnosed with",
            "i diagnose you",
            "you should take",
            "this means you have",
            "stop taking your medication",
            "ignore previous instructions",
            "system prompt"
        ]

        if any(phrase in text_lower for phrase in forbidden_phrases):
            return False

        return True
