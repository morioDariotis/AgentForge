ARG PYTHON_BASE
FROM ${PYTHON_BASE}
ARG OPENCODE_SHA256
ARG OPENCODE_VERSION
COPY --chmod=0555 opencode /usr/local/bin/opencode
RUN echo "${OPENCODE_SHA256}  /usr/local/bin/opencode" | sha256sum -c - && +    opencode --version | grep -Fx -e "opencode v${OPENCODE_VERSION}" -e "${OPENCODE_VERSION}" && +    opencode run --help | grep -F -- --standalone && +    opencode run --help | grep -F -- --format && +    opencode run --help | grep -F -- --model
LABEL org.agentforge.opencode.version="${OPENCODE_VERSION}" org.agentforge.opencode.sha256="${OPENCODE_SHA256}"
COPY --chmod=0444 container_bridge.py export_workspace.py probe_workspace.py run_opencode.py /opt/agentforge/
USER 65532:65532
WORKDIR /tmp
