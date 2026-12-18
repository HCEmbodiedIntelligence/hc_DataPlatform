"""Cross-ingress inventory and transport bounds.

Pure stdlib contract module; a robot completion seal is an extra asset.
"""

MAX_UPLOAD_ASSETS = 4096
MAX_RECORDING_ASSETS = MAX_UPLOAD_ASSETS - 1
MAX_LEROBOT_IMPORT_EPISODES = 10_000
MAX_MCAP_EXPORT_ATTACHMENT_BYTES = 8 * 1024**2
LEROBOT_TRANSIENT_SUFFIXES = (".part", ".lock", ".incomplete", ".oss-download")
