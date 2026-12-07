"""Downloads the Tanglish converter model (about 13 MB) into models/xlit/onnx_model.
Only the model data files are downloaded - no code. Model: harshitv804/Indic-Transliterate (Apache 2.0).

Run from the project folder:   python tools\\get_xlit_model.py
"""
from pathlib import Path
from huggingface_hub import snapshot_download

HOME = Path(__file__).resolve().parent.parent / "models" / "xlit"
snapshot_download(repo_id="harshitv804/Indic-Transliterate",
                  allow_patterns=["onnx_model/*.onnx", "onnx_model/*.json"], local_dir=HOME)
print("Done:", sorted(p.name for p in (HOME / "onnx_model").iterdir()))
