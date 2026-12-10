FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DENO_INSTALL=/usr/local \
    PATH="/usr/local/bin:${PATH}"

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    curl \
    unzip \
    ca-certificates \
    fonts-lato \
    fonts-dejavu-core \
    libcairo2 \
    libpango-1.0-0 \
    libpangocairo-1.0-0 \
    libjpeg62-turbo \
    libgif7 \
    librsvg2-2 \
    libpixman-1-0 \
    && curl -fsSL https://deno.land/install.sh | sh \
    && rm -rf /var/lib/apt/lists/*

# Install bgutil PO Token HTTP server v2.0.2 (Deno) to bypass datacenter bot checks
RUN curl -fsSL https://github.com/Brainicism/bgutil-ytdlp-pot-provider/archive/refs/tags/2.0.2.tar.gz \
      | tar -xz -C /opt \
    && mv /opt/bgutil-ytdlp-pot-provider-2.0.2 /opt/bgutil-pot \
    && cd /opt/bgutil-pot/server \
    && deno install --allow-scripts=npm:canvas --frozen \
    && test -d /opt/bgutil-pot/server/node_modules \
    && test -f /opt/bgutil-pot/server/src/main.ts

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -U "yt-dlp[default]" -r requirements.txt

COPY . .
RUN chmod +x /app/start.sh

CMD ["/app/start.sh"]
