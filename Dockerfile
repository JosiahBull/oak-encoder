FROM python:3.13-slim-trixie AS base
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/* \
    && ffmpeg -hide_banner -encoders 2>/dev/null | grep -q libx265 \
    && ffmpeg -hide_banner -filters 2>/dev/null | grep -q zscale
WORKDIR /app
COPY oak_encoder/ oak_encoder/
USER 568:3003

FROM base AS test
COPY tests/ tests/
RUN python -m unittest discover -s tests -v
RUN python -c "import oak_encoder.engine, oak_encoder.worker, oak_encoder.web"
RUN touch /tmp/tested

FROM base
COPY --from=test /tmp/tested /app/tested
ARG REVISION=dev
LABEL org.opencontainers.image.source="https://github.com/JosiahBull/oak-encoder" org.opencontainers.image.revision=$REVISION
ENTRYPOINT ["python","-m"]
CMD ["oak_encoder.worker"]
