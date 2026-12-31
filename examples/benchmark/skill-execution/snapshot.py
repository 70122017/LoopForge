"""Appended to the packaged verifier. Keep only a digest, never publish the file."""

if __name__ == "__main__":
    import hashlib
    import os
    from pathlib import Path

    artifact = Path(os.getenv("HARBOR_WORKSPACE_DIR", "/workspace")) / "result.json"
    verifier = Path(os.getenv("HARBOR_REWARD_JSON", "/logs/verifier/reward.json")).parent
    if not artifact.is_symlink() and artifact.is_file() and artifact.stat().st_size <= 4096:
        (verifier / "delivery.sha256").write_text(hashlib.sha256(artifact.read_bytes()).hexdigest())
