ARG PYTHON_BASE=scratch
FROM ${PYTHON_BASE}
ARG OPENCODE_SHA256
ARG OPENCODE_VERSION
COPY --chmod=0555 opencode /usr/local/bin/opencode
RUN set -eu; \
    printf '%s  %s\n' "$OPENCODE_SHA256" /usr/local/bin/opencode | sha256sum -c -; \
    version="$(opencode --version)"; \
    printf '%s\n' "$version" | grep -Fx -e "opencode v$OPENCODE_VERSION" -e "$OPENCODE_VERSION"; \
    help="$(opencode run --help)"; \
    for flag in --standalone --format --model; do \
        printf '%s\n' "$help" | grep -Fq -- "$flag"; \
    done
LABEL org.agentforge.opencode.version="${OPENCODE_VERSION}" org.agentforge.opencode.sha256="${OPENCODE_SHA256}"
LABEL org.agentforge.workspace.bundle="1"
RUN install -d -o 0 -g 0 -m 0755 /opt/agentforge
COPY --chown=0:0 container_bridge.py export_workspace.py probe_workspace.py run_opencode.py /opt/agentforge/
COPY --chown=0:0 generic_workspace.py workspace_bundle.py /opt/agentforge/
RUN chmod 0444 /opt/agentforge/*.py && chmod 0555 /opt/agentforge
USER 65532:65532
WORKDIR /tmp
