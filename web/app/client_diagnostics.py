"""Reduce browser error reports to technical details safe to keep."""

import re


def browser_family(user_agent: str) -> str:
    # Edge also advertises Chrome, and Chrome also advertises Safari.
    for family, token in (
        ("Edge", r"Edg(?:A|iOS)?"), ("Firefox", r"(?:Firefox|FxiOS)"),
        ("Chrome", r"(?:Chrome|CriOS)"), ("Safari", "Version"),
    ):
        if family == "Safari" and "Safari/" not in user_agent:
            continue
        match = re.search(rf"\b{token}/([0-9]{{1,3}})\b", user_agent[:1024])
        if match:
            return f"{family} {match[1]}"
    return "inconnu"


def error_summary(message: str) -> str:
    """Keep recognizable causes, never raw exception text or response bodies."""
    status = re.match(
        r"(?:Error: )?(?:envoi de la fenêtre [0-9]+ refusé|Google Drive a refusé [A-Z]+) "
        r"\(([45][0-9]{2})\)", message,
    )
    if status:
        return f"HTTP {status[1]}"
    message = message.casefold()
    for summary, phrases in (
        ("Encoding error", ("encoding error", "encodingerror")),
        ("Espace local insuffisant", ("quotaexceedederror", "quota exceeded")),
        ("Stockage local indisponible", ("getdirectory",)),
        ("Accès au fichier refusé", ("notallowederror", "permission denied")),
        ("Format non pris en charge", ("notsupportederror", "not supported")),
        ("Lecture du fichier impossible", ("lecture du fichier impossible", "notreadableerror")),
        ("network error", ("network error", "networkerror", "failed to fetch",
                           "load failed", "serveur injoignable", "le réseau a lâché")),
        ("Stockage distant indisponible", ("google drive injoignable", "stockage vidéo non configuré")),
        ("Traitement abandonné", ("traitement abandonné", "aborterror")),
    ):
        if any(phrase in message for phrase in phrases):
            return summary
    return "Erreur non identifiée"
