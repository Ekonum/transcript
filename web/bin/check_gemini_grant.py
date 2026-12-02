"""Verify Transcript's managed Gemini grant before switching live jobs."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.secrets import BrokerAuth, GeminiGrantKey, SecretError
from app.settings import Settings
from cloud_transcription import CloudTranscriptionError, GeminiClient


def check(config: Settings) -> int:
    try:
        key = GeminiGrantKey(url=config.broker_url, auth=BrokerAuth.from_settings(config)).get()
    except SecretError as exc:
        print(f"Remise Gemini refusée ou indisponible. {exc}", file=sys.stderr)
        return 1
    try:
        models = GeminiClient(key, timeout=15).check_access()["models"]
    except CloudTranscriptionError:
        # Provider details can contain request data. Only report the failed step.
        print("Remise obtenue. La lecture du catalogue Gemini a échoué.", file=sys.stderr)
        return 1
    if not models:
        print("Remise obtenue. Google a renvoyé un catalogue de modèles vide.", file=sys.stderr)
        return 1
    print("Accord Gemini de Transcript remis. Catalogue Google accessible.")
    return 0


if __name__ == "__main__":
    raise SystemExit(check(Settings.from_env()))
