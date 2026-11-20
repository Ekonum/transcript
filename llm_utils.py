import json
from typing import Dict, List

def build_llm_speaker_prompt(transcript_text: str) -> str:
    """
    Builds a prompt for a local LLM to identify speakers based on transcript content.
    """
    return f"""Voici le début d'une transcription de réunion. 
Identifie les noms des interlocuteurs (ex: SPEAKER_00 est Jean Dupont) en te basant sur les salutations et le contexte.
Renvoie UNIQUEMENT un objet JSON comme ceci: {{"SPEAKER_00": "Nom Prénom", "SPEAKER_01": "Nom Prénom"}}

Transcription:
{transcript_text[:3000]}
"""

def build_llm_title_prompt(transcript_text: str) -> str:
    """
    Builds a prompt for a local LLM to generate a professional title.
    """
    return f"""Voici une transcription de réunion. Génère un titre court et professionnel qui résume le sujet principal.
Renvoie UNIQUEMENT le titre, sans commentaires.

Transcription:
{transcript_text[:5000]}
"""

class LLMProcessor:
    """
    Placeholder for local LLM integration (MLX-LM or similar).
    For now, provides structure for AI-driven post-processing.
    """
    def __init__(self, model_name: str = "mlx-community/Llama-3-8B-Instruct-4bit"):
        self.model_name = model_name

    def process_transcript(self, transcript_text: str) -> Dict[str, str]:
        # Logic to call mlx-lm or similar would go here
        return {
            "title": "Réunion de travail",
            "speakers": {}
        }
