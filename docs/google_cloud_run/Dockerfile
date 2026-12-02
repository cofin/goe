# SPDX-FileCopyrightText: 2016 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

FROM google/cloud-sdk:slim
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

ARG PYTHON_VERSION=3.12
ARG GOE_WHEEL=goe_framework-*.whl

ENV OFFLOAD_HOME=/opt/goe/offload \
    UV_PYTHON_INSTALL_DIR=/opt/uv/python \
    UV_LINK_MODE=copy \
    PATH="/opt/goe/offload/.venv/bin:${PATH}" \
    OFFLOAD_LISTENER_HOST=0.0.0.0 \
    OFFLOAD_LISTENER_PORT=8080

RUN mkdir -p "${OFFLOAD_HOME}/conf" "${OFFLOAD_HOME}/lib" "${OFFLOAD_HOME}/log"
RUN uv venv --python "${PYTHON_VERSION}" "${OFFLOAD_HOME}/.venv"

COPY offload.env "${OFFLOAD_HOME}/conf/offload.env"
COPY ${GOE_WHEEL} "${OFFLOAD_HOME}/lib/"

# Installs goe-framework and vertebra-core>=0.8.0 companion wheels, including pure-Rust
# Oracle TTC (.zip/ewallet.pem wallet support without Instant Client), BigQuery,
# DuckDB 2.0, multicloud object storage, and the bundled vtb server runtime.
RUN uv pip install --python "${OFFLOAD_HOME}/.venv/bin/python" \
    ${OFFLOAD_HOME}/lib/${GOE_WHEEL}

EXPOSE 8080
ENTRYPOINT ["goe"]
CMD ["listener", "start", "--with-workers"]
