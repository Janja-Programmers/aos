FROM python:3.14.6-slim-bookworm@sha256:86f975aca15cf04a40b399eebede9aea7c82eae084d1f1a0a6ef6bcaae871a30

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV PIP_NO_CACHE_DIR=1
ENV HF_HUB_OFFLINE=1
ENV TRANSFORMERS_OFFLINE=1
ENV TOKENIZERS_PARALLELISM=false

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        curl \
        libgomp1 \
        libstdc++6 \
        g++ \
        make \
        patchelf \
        opencc \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.lock /app/requirements.lock

# All Python packages remain pinned and hash-verified.
RUN python -m pip install --no-cache-dir --require-hashes -r /app/requirements.lock \
    && python -m pip check

# fastText 0.9.3 is compiled from source for Python 3.14. Some builds omit
# DT_NEEDED for libstdc++, leaving C++ ABI symbols unresolved at import time.
# Declare the ELF dependency on the extension rather than globally preloading
# libraries or bypassing package integrity checks.
RUN python - <<'PY'
import importlib.util
import subprocess

spec = importlib.util.find_spec("fasttext_pybind")
if spec is None or not spec.origin:
    raise RuntimeError("fasttext_pybind native extension was not installed")

extension = spec.origin
needed = subprocess.check_output(["patchelf", "--print-needed", extension], text=True).splitlines()
if "libstdc++.so.6" not in needed:
    subprocess.run(["patchelf", "--add-needed", "libstdc++.so.6", extension], check=True)

import fasttext  # noqa: E402
print(f"fastText detector runtime import: OK ({extension})")
PY

# Preserve the executable-stack remediation for CTranslate2 extensions.
RUN python - <<'PY'
import glob
import os
import subprocess
import ctranslate2

package_dir = os.path.dirname(ctranslate2.__file__)
shared_objects = glob.glob(os.path.join(package_dir, "*.so"))

for so_path in shared_objects:
    print(f"Clearing executable stack flag: {so_path}")
    subprocess.run(
        ["patchelf", "--clear-execstack", so_path],
        check=False,
    )
PY

COPY app /app/app

RUN addgroup --system --gid 10001 aos \
    && adduser --system --uid 10001 --ingroup aos --home /nonexistent --no-create-home aos \
    && chown -R aos:aos /app

USER 10001:10001

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
