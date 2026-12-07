# Slim image that installs the package and runs the test suite + demo.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app
COPY pyproject.toml README.md LICENSE MANIFEST.in ./
COPY src ./src
COPY tests ./tests
COPY scripts ./scripts
COPY examples ./examples
# docs/ is not decoration: tests/test_docs_examples.py executes the Python
# blocks in docs/quickstart.md and README.md, so the suite fails without it.
COPY docs ./docs

RUN pip install --upgrade pip && pip install -e . && pip install pytest

# The suite runs from the repository root, where tests/ and docs/ both live.
# test_docs_examples executes the documented quickstart, so this step fails if
# the docs and the API disagree.
RUN python -m pytest -q tests && python examples/01_quickstart.py && python scripts/demo.py

CMD ["python", "scripts/demo.py"]
