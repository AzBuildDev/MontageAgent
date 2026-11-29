# Third-party notices

This repository contains integration code, not model weights. Model downloads,
caches and packaged model files are intentionally excluded from source exports.

- `Qwen/Qwen3.5-9B` is loaded only from an explicitly pinned local revision.
  Its upstream repository license and notices govern the model assets.
- `google/gemma-4-12B-it` is loaded only from an explicitly pinned local
  revision. Gemma model assets are governed by Google's upstream terms, not by
  this repository's Apache-2.0 license.
- `google/siglip2-base-patch16-224` is the documented Retrieval v1 candidate.
  It is not bundled and remains subject to explicit approval and its upstream
  license before production use.
- PyTorch, Transformers, OpenCV, NumPy, Pillow, jsonschema,
  lm-format-enforcer and the other packages in `requirements-windows.txt`
  retain their respective upstream licenses.
- FFmpeg/ffprobe are external runtime tools. Their build configuration and
  applicable LGPL/GPL terms must be reviewed independently.

The project license covers only repository-authored source and documentation.
Operators are responsible for retaining all notices supplied with external
models, runtimes and redistributable binaries.
