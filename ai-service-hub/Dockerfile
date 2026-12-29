FROM python:3.12-slim AS builder
WORKDIR /opt/course
RUN pip install --no-cache-dir uv==0.13.15
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --group deploy --no-dev --no-install-project

FROM python:3.12-slim
WORKDIR /opt/course
COPY --from=builder /opt/course/.venv .venv
COPY src/ src/
COPY alembic_ai/ alembic_ai/
COPY alembic_billing/ alembic_billing/
COPY demo.py showcase.py ./
ENV PYTHONPATH=/opt/course/src PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
USER 10001
CMD ["/opt/course/.venv/bin/python", "showcase.py"]
