ARG AF04_BASE=agentforge-af03-local:2.4.3
FROM ${AF04_BASE} AS tools
USER 0:0
COPY locked.txt /tmp/locked.txt
COPY wheels/ /wheels/
RUN python -m pip --isolated install --disable-pip-version-check --no-cache-dir \
    --no-deps --require-hashes --no-index --find-links=/wheels --prefix=/toolchain -r /tmp/locked.txt

FROM ${AF04_BASE}
COPY --from=tools /toolchain/ /usr/local/
USER 65532:65532
