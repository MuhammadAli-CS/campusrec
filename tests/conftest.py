import os

# Keep the suite fast and deterministic: no model download, TF-IDF path only.
# Run `CAMPUSREC_EMBEDDINGS=on pytest` to exercise the embedding path too.
os.environ.setdefault("CAMPUSREC_EMBEDDINGS", "off")
