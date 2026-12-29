FROM docker.m.daocloud.io/library/python:3.13-slim

ENV TZ=Asia/Shanghai \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy

RUN ln -snf /usr/share/zoneinfo/$TZ /etc/localtime && echo $TZ > /etc/timezone

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

WORKDIR /app

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY app ./app

RUN mkdir -p /app/data

EXPOSE 15081

CMD ["uv", "run", "--no-dev", "uvicorn", "app.main:get_app", "--factory", "--host", "0.0.0.0", "--port", "15081", "--workers", "1"]
