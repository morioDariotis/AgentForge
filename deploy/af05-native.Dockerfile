ARG PYTHON_BASE=scratch
FROM ${PYTHON_BASE}
LABEL org.agentforge.native.version="1.0.3" org.agentforge.workspace.bundle="1"
RUN install -d -o 0 -g 0 -m 0755 /opt/agentforge
COPY --chown=0:0 generic_workspace.py probe_workspace.py /opt/agentforge/
COPY --chown=0:0 native_context.py native_limits.py native_tools.py native_worker.py container_bridge.py workspace_bundle.py /opt/agentforge/
RUN chmod 0444 /opt/agentforge/*.py && chmod 0555 /opt/agentforge
USER 65532:65532
WORKDIR /tmp
