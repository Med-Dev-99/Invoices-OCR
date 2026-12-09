# Pinned by digest; Dependabot proposes updates.
FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7

# Debian security updates are installed on top of the pinned base image. CI passes the ISO week
# as APT_REFRESH, so this layer and those after it are rebuilt at least once a week.
# ImageMagick: LiteParse reads image uploads with it.
# Tesseract language data: only used when OCR_BACKEND=tesseract (LiteParse bundles Tesseract itself).
ARG APT_REFRESH=manual
RUN echo "packages refreshed for: $APT_REFRESH" \
 && apt-get update \
 && apt-get upgrade -y \
 && apt-get install -y --no-install-recommends imagemagick \
      tesseract-ocr-eng tesseract-ocr-fra tesseract-ocr-ara \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --create-home ocr

WORKDIR /srv
COPY requirements-lock.txt .
RUN pip install --no-cache-dir --upgrade pip \
 && pip install --no-cache-dir -r requirements-lock.txt

USER ocr
# Bake the OCRia-nano-1 model into the image: no download when the container starts.
# Retried: the download from the model host fails now and then.
RUN for _ in 1 2 3; do lit models pull ocria-nano && exit 0; sleep 10; done; exit 1

COPY --chown=ocr app app
COPY --chown=ocr samples samples
ENV OCR_DATA_DIR=/home/ocr/data \
    OCR_TESSDATA_PATH=/usr/share/tesseract-ocr/5/tessdata \
    PYTHONUNBUFFERED=1
RUN mkdir -p /home/ocr/data

# Which commit this image was built from. Last, so a new commit does not rebuild the layers above.
# The deploy gateway checks these labels, and the app reports APP_REVISION in /api/health.
ARG GIT_SHA=dev
LABEL org.opencontainers.image.source="https://github.com/Med-Dev-99/Invoices-OCR" \
      org.opencontainers.image.revision="$GIT_SHA" \
      org.opencontainers.image.title="Invoices OCR"
ENV APP_REVISION=$GIT_SHA

# 8000: the web app and API. 9101: Prometheus metrics, for the Docker network only.
EXPOSE 8000 9101
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --start-interval=3s --retries=3 \
  CMD python -c "import urllib.request as u; u.urlopen(u.Request('http://127.0.0.1:8000/api/health', headers={'Host': 'localhost'}), timeout=4)"
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
