FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg git ca-certificates \
 && rm -rf /var/lib/apt/lists/*

# rea-video från uppströms (fäst gärna vid en commit eller tagg för reproducerbara byggen)
ARG REA_VIDEO_REF=main
RUN pip install --no-cache-dir "rea-video[ocr,asr] @ git+https://github.com/JuneYaooo/rea-video@${REA_VIDEO_REF}" yt-dlp

WORKDIR /app
COPY server ./server
COPY web ./web

ENV REA_WEB_HOST=0.0.0.0 REA_WEB_PORT=8000 REA_WEB_DATA=/data
VOLUME /data
EXPOSE 8000

# Modellfilerna (ljudseparering m.m.) laddas ner första gången och sparas här
ENV HOME=/data/home

# Sätt REA_WEB_TOKEN när du kör containern, annars kan alla med adressen ladda upp videor.
CMD ["python", "server/app.py"]
