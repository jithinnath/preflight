FROM ghcr.io/berriai/litellm@sha256:82cf850efed986f1ccef9a0b1d4c05b142636a33c13fca14e740fe7d0e1ce735

COPY --chmod=0444 infrastructure/litellm/config.yaml /gateway-config.yaml
COPY --chmod=0444 infrastructure/litellm/serve.py /gateway-serve.py
ENV CONFIG_FILE_PATH=/gateway-config.yaml \
    LITELLM_LOG=CRITICAL \
    LITELLM_LOCAL_MODEL_COST_MAP=True \
    PYTHON_DOTENV_DISABLED=1
EXPOSE 4000
ENTRYPOINT ["python", "/gateway-serve.py"]
CMD []
