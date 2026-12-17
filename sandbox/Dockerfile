FROM ubuntu:24.04

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    bash \
    bash-completion \
    ca-certificates \
    curl \
    fd-find \
    git \
    jq \
    less \
    locales \
    ncurses-term \
    procps \
    python3 \
    python3-pip \
    ripgrep \
    vim \
    && locale-gen en_US.UTF-8 \
    && update-locale LANG=en_US.UTF-8 \
    && apt-get clean && rm -rf /var/lib/apt/lists/*

ENV LANG=C.UTF-8
ENV PYTHONUNBUFFERED=1

COPY requirements.txt .
RUN pip3 install --no-cache-dir --break-system-packages -r requirements.txt

COPY app.py .

RUN groupadd --gid 10001 sandbox \
    && useradd --uid 10001 --gid 10001 --create-home --shell /bin/bash sandbox \
    && mkdir -p /workspace /tmp/sandbox-homes \
    && chown -R 10001:10001 /app /workspace /tmp/sandbox-homes

USER 10001:10001

EXPOSE 8099

CMD ["python3", "-m", "uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8099"]
