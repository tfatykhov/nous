# The separate box (F125): the images of its containers. The build context is this folder alone.
#   small: python and the one-file programs.
#   box:   where commands run; its command server, and the tools a command may use. A new tool is a line here.
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS base
# Docker gives a new volume the owner of the image's folder it is mounted on, also when another container mounted the
# volume first: each writer's folder is made here, with its owner. 2000 is the work user, 65534 is nobody.
RUN useradd --uid 2000 --user-group --no-create-home --home-dir /work/.home --shell /bin/bash work \
    && install -d -o 2000 -g 2000 /work /store /status-keeper /keeper \
    && install -d -o 65534 -g 65534 /status-gate /status-relay \
    && install -d /status /run/nous-box
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /srv

FROM base AS small
COPY *.py /srv/

FROM base AS box
RUN apt-get update && apt-get install -y --no-install-recommends \
    bash ca-certificates curl file git jq less make patch procps ripgrep sqlite3 tree unzip xz-utils zip \
    gcc g++ libc6-dev pkg-config \
    postgresql-17 postgresql-17-pgvector \
    && rm -rf /var/lib/apt/lists/* \
    && find / -xdev -type f -perm /6000 -exec chmod a-s {} +
COPY --from=node:22-slim@sha256:be979e5523c76fa4d5ca4ebd3099078f220aa47ec39c48ad5b5df9314debd6eb /usr/local/bin/node /usr/local/bin/
COPY --from=node:22-slim@sha256:be979e5523c76fa4d5ca4ebd3099078f220aa47ec39c48ad5b5df9314debd6eb /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx
COPY server.py /srv/
CMD ["python", "/srv/server.py"]
