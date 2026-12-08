# leanpage with Debian's Chromium. Build:  docker build -t leanpage .
# Check:   docker run --rm leanpage doctor
# Use:     docker run --rm leanpage get https://example.com
FROM python:3.12-slim-bookworm

# Chromium brings its own libraries; the fonts are what pages expect to find.
RUN apt-get update \
 && apt-get install -y --no-install-recommends chromium fonts-liberation fonts-noto-color-emoji \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /opt/leanpage
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir .

# Chromium's own sandbox needs privileges a default container does not have, and the
# container already is the boundary. Shared memory: Docker gives /dev/shm 64 MB, leanpage
# notices and uses the temp dir instead, so `--shm-size` is optional.
ENV LEANPAGE_SANDBOX=0 \
    PYTHONUNBUFFERED=1

RUN useradd --create-home --uid 10001 leanpage
USER leanpage
WORKDIR /home/leanpage

# No init process is required: leanpage collects the processes it starts, even as PID 1.
ENTRYPOINT ["leanpage"]
CMD ["doctor"]
